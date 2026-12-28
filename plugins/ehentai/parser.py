"""
EHentai 三级 HTML 解析器 (plugins/ehentai/parser.py)，基于 lxml.html。
"""

from __future__ import annotations

from datetime import datetime, timezone
import html
import re
from typing import Any
from urllib.parse import urljoin

from lxml import html as lxml_html

_GALLERY_URL_RE = re.compile(r"/g/(\d+)/([0-9a-fA-F]+)/?")
_PAGE_URL_RE = re.compile(r"/s/([0-9a-fA-F]+)/(\d+)-(\d+)")
_LENGTH_PAGES_RE = re.compile(r"(\d+)\s*pages?", re.IGNORECASE)
_POSTED_RE = re.compile(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})")
_NL_RE = re.compile(r"nl\(['\"]([^'\"]+)['\"]\)")
_BG_URL_RE = re.compile(r"url\((['\"]?)(https?://[^)'\"]+)\1\)")
_ARCHIVER_URL_RE = re.compile(
    r"((?:https?://[^'\"\s<>]+/)?archiver\.php\?[^'\"\s<>]+)",
    re.IGNORECASE,
)
_ARCHIVER_KEY_RE = re.compile(
    r"(?:&amp;|&|\?)or=([^'\"\s<>&]+)",
    re.IGNORECASE,
)


class EHQuotaExhaustedError(RuntimeError):
    """509.gif 图片配额耗尽错误"""


class EHBanError(RuntimeError):
    """IP 临时封禁或 Sad Panda 拒绝访问"""


class EHAuthError(RuntimeError):
    """未登录或 Cookies 失效"""


def check_eh_page_health(
    html_text: str,
    *,
    status_code: int = 200,
    content_type: str = "",
) -> None:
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
    doc = lxml_html.fromstring(html_text)

    favcat_names: dict[int, str] = {i: f"Favorites {i}" for i in range(10)}
    favcat_counts: dict[int, int] = {}
    fp_nodes = doc.xpath("//div[contains(concat(' ', normalize-space(@class), ' '), ' fp ')]")
    cat_idx = 0
    for fp in fp_nodes:
        onclick = fp.get("onclick") or ""
        m_cat = re.search(r"favcat=(\d+)", onclick)
        idx = int(m_cat.group(1)) if m_cat else cat_idx
        if 0 <= idx <= 9:
            divs = fp.xpath("./div")
            if divs:
                name_txt = "".join(divs[-1].itertext()).strip()
                if name_txt:
                    favcat_names[idx] = name_txt
                # 真实 E-Hentai 收藏夹块为 3 个子 div：[数量, 图标, 名称]
                if len(divs) >= 3:
                    cnt_txt = "".join(divs[0].itertext()).strip()
                    if cnt_txt.isdigit():
                        favcat_counts[idx] = int(cnt_txt)
        cat_idx += 1

    galleries: list[dict[str, str]] = []
    seen_gids: set[str] = set()
    for a in doc.xpath("//a[@href]"):
        href = str(a.get("href") or "")
        m = _GALLERY_URL_RE.search(href)
        if not m:
            continue
        gid, token = m.group(1), m.group(2)
        if gid in seen_gids:
            continue
        seen_gids.add(gid)
        title_node = a.xpath(".//*[contains(@class,'glink')]")
        title_txt = (
            "".join(title_node[0].itertext()).strip()
            if title_node
            else "".join(a.itertext()).strip()
        )
        galleries.append(
            {
                "gid": gid,
                "token": token,
                "url": urljoin(base_url, f"/g/{gid}/{token}/"),
                "title": title_txt or gid,
            }
        )

    next_url: str | None = None
    next_links = doc.xpath("//a[@id='dnext' or @id='unext']/@href")
    if next_links:
        cand = str(next_links[0]).strip()
        if cand and cand != "#":
            next_url = urljoin(base_url, cand)

    return {
        "favcat_names": favcat_names,
        "favcat_counts": favcat_counts,
        "galleries": galleries,
        "next_url": next_url,
    }


def parse_gallery_page(html_text: str, base_url: str = "https://e-hentai.org") -> dict[str, Any]:
    """
    解析图集主页 (/g/{gid}/{token}/?p=N)：
    - title (gn), title_jpn (gj), category, uploader, posted_at, total_pages, cover_url
    - tags: [{namespace, name}]
    - pages: [(page_num, page_url)]
    - next_url: 图集内部翻页链接
    """
    check_eh_page_health(html_text)
    doc = lxml_html.fromstring(html_text)

    gn = doc.xpath("//h1[@id='gn']")
    gj = doc.xpath("//h1[@id='gj']")
    title = "".join(gn[0].itertext()).strip() if gn else ""
    title_jpn = "".join(gj[0].itertext()).strip() if gj else ""

    cat_node = doc.xpath("//div[@id='gdc']")
    category = "".join(cat_node[0].itertext()).strip() if cat_node else ""

    uploader_node = doc.xpath("//div[@id='gdn']")
    uploader = "".join(uploader_node[0].itertext()).strip() if uploader_node else ""

    gdd_text = "".join(doc.xpath("//div[@id='gdd']//text()"))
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
    gd1_style = "".join(doc.xpath("//div[@id='gd1']//div/@style"))
    m_bg = _BG_URL_RE.search(gd1_style)
    if m_bg:
        cover_url = m_bg.group(2)

    tags: list[dict[str, str]] = []
    seen_tags: set[tuple[str, str]] = set()
    for tr in doc.xpath("//div[@id='taglist']//tr"):
        tds = tr.xpath("./td")
        if len(tds) < 2:
            continue
        ns = "".join(tds[0].itertext()).strip().rstrip(":").lower() or "misc"
        for a in tds[1].xpath(".//a"):
            t_name = "".join(a.itertext()).strip()
            if t_name and (ns, t_name.lower()) not in seen_tags:
                seen_tags.add((ns, t_name.lower()))
                tags.append({"namespace": ns, "name": t_name, "translated_name": ""})

    pages: list[tuple[int, str]] = []
    seen_pnums: set[int] = set()
    for a in doc.xpath("//div[@id='gdt']//a[@href]"):
        href = str(a.get("href") or "")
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
    ptt_next = doc.xpath("//table[contains(@class,'ptt')]//td[last()]/a/@href")
    if ptt_next:
        cand = str(ptt_next[0]).strip()
        if cand and cand != "#":
            next_url = urljoin(base_url, cand)

    m_arch_url = _ARCHIVER_URL_RE.search(html_text)
    archiver_url = urljoin(base_url, html.unescape(m_arch_url.group(1).strip())) if m_arch_url else ""
    m_arch = _ARCHIVER_KEY_RE.search(archiver_url or html_text)
    archiver_key = m_arch.group(1).strip() if m_arch else ""

    return {
        "title": title,
        "title_jpn": title_jpn,
        "category": category,
        "uploader": uploader,
        "posted_at": posted_at,
        "total_pages": total_pages,
        "cover_url": cover_url,
        "archiver_url": archiver_url,
        "archiver_key": archiver_key,
        "tags": tags,
        "pages": pages,
        "next_url": next_url,
    }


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
    doc = lxml_html.fromstring(html_text)

    imgs = doc.xpath("//img[@id='img']/@src")
    img_url = str(imgs[0]).strip() if imgs else ""
    if "509.gif" in img_url.lower():
        raise EHQuotaExhaustedError("触发 509.gif 图片流量配额耗尽，已停止本轮下载")

    nl_token = ""
    lf_nodes = doc.xpath("//a[@id='loadfail']/@onclick")
    if lf_nodes:
        m_nl = _NL_RE.search(str(lf_nodes[0]))
        if m_nl:
            nl_token = m_nl.group(1)
    if not nl_token:
        m_nl2 = _NL_RE.search(html_text)
        if m_nl2:
            nl_token = m_nl2.group(1)

    return {
        "image_url": img_url,
        "nl_token": nl_token,
    }
