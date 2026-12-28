"""
EHentai 官方 Archiver 协议与压缩包下载解压模块 (plugins/ehentai/archiver.py)。

参考 z-mio/ehentai_bot (utiles/ehArchiveD.py) 实现：
1. 获取图集 archiver_key（优先复用图集页内嵌值，缺失时通过 api.php gdata 获取）
2. 查询下载所需 GP 并按指定画质档位（orig 原图 / resample 压缩图）请求 archiver.php 获取直链
3. 复用 core.creeper.Downloader 流式原子断点续传下载压缩包，校验非 HTML / 合法 ZIP
4. 后台线程安全解压、自然排序重命名原子落盘（防 Zip Slip、清理临时压缩包）并 best-effort 销毁远端会话
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import html
import os
import posixpath
import re
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse
import zipfile

from core.creeper import logger
from core.media_probe import classify_media_ext
from plugins.ehentai.parser import (
    EHAuthError,
    EHBanError,
    EHQuotaExhaustedError,
    check_eh_page_health,
)

VALID_IMAGE_QUALITIES = ("orig", "resample")

_GID_TOKEN_RE = re.compile(r"/g/(\d+)/([0-9a-fA-F]+)")
_DOC_LOCATION_RE = re.compile(r'document\.location\s*=\s*"([^"]+)"')
_CONTINUE_LINK_RE = re.compile(
    r'<a\b[^>]*\bid=["\']continue["\'][^>]*\bhref=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_ARCHIVE_HREF_RE = re.compile(r'href=["\'](https?://[^"\']+/archive/[^"\']+)["\']', re.IGNORECASE)
_GP_COST_RE = re.compile(r"<strong>\s*(?:([\d,]+)\s*GP|(Free!))\s*</strong>", re.IGNORECASE)
_NAT_SPLIT_RE = re.compile(r"(\d+)")
_PAGE_FILE_RE = re.compile(r"^(\d+)\.([A-Za-z0-9]+)$")

_INSUFFICIENT_GP_MARKERS = (
    "insufficient funds",
    "you do not have enough funds",
    "not enough gp",
    "not enough credits",
    "insufficient gp",
    "you have reached your image limit",
)

_LOGIN_REDIRECT_MARKERS = (
    "bounce_login",
    "forums.e-hentai.org",
    "act=login",
)

_ARCHIVE_FORM_MAP: dict[str, dict[str, str]] = {
    "orig": {
        "dltype": "org",
        "dlcheck": "Download Original Archive",
    },
    "resample": {
        "dltype": "res",
        "dlcheck": "Download Resample Archive",
    },
}


class EHGpInsufficientError(RuntimeError):
    """账号 GP 或免费归档流量不足，无法通过 Archiver 下载压缩包"""


class EHArchiveDownloadError(RuntimeError):
    """Archiver 链路解析、压缩包下载或解压校验失败（非封禁/非登录失效）"""


@dataclass
class ArchiveDownloadResult:
    """压缩包下载与解压结果"""

    extracted_pages: list[tuple[int, str, int]]
    download_url: str
    required_gp: int | None
    archive_bytes: int
    image_quality: str


def normalize_image_quality(value: Any) -> str:
    raw = str(value or "orig").strip().lower()
    return raw if raw in VALID_IMAGE_QUALITIES else "orig"


def parse_gid_token(url: str) -> tuple[int, str] | None:
    m = _GID_TOKEN_RE.search(str(url or ""))
    if not m:
        return None
    return int(m.group(1)), m.group(2)


def _quality_label(image_quality: str) -> str:
    return "压缩图" if normalize_image_quality(image_quality) == "resample" else "原图"


def _archiver_url(base_url: str, gid: int | str, token: str, archiver_key: str = "") -> str:
    base = f"{base_url.rstrip('/')}/archiver.php?gid={gid}&token={token}"
    key = str(archiver_key or "").strip()
    return f"{base}&or={key}" if key else base


def resolve_archiver_url(
    base_url: str,
    gid: int | str,
    token: str,
    *,
    existing_url: str = "",
    existing_key: str = "",
) -> str:
    """解析 archiver.php 请求地址：优先原样复用图集页内嵌链接，否则按 gid/token（及可选 or）构造。"""
    clean_url = html.unescape(str(existing_url or "").strip())
    if clean_url:
        return urljoin(base_url.rstrip("/") + "/", clean_url)
    return _archiver_url(base_url, gid, token, existing_key)


def _build_start_download_url(raw_url: str) -> str:
    clean = html.unescape(str(raw_url or "").strip())
    if not clean:
        return ""
    qs = parse_qs(urlparse(clean).query, keep_blank_values=True)
    if "start" in qs:
        return clean
    sep = "&" if "?" in clean else "?"
    return f"{clean}{sep}start=1"


def _summarize_html_snippet(raw_html: str, max_len: int = 120) -> str:
    stripped = re.sub(r"<script\b[^>]*>.*?</script>", " ", raw_html or "", flags=re.IGNORECASE | re.DOTALL)
    stripped = re.sub(r"<style\b[^>]*>.*?</style>", " ", stripped, flags=re.IGNORECASE | re.DOTALL)
    stripped = re.sub(r"<[^>]+>", " ", stripped)
    text = re.sub(r"\s+", " ", html.unescape(stripped)).strip()
    if len(text) > max_len:
        return text[:max_len] + "..."
    return text


def _has_insufficient_gp_marker(text: str) -> bool:
    low = (text or "").lower()
    return any(marker in low for marker in _INSUFFICIENT_GP_MARKERS)


def parse_required_gp(archiver_html: str, image_quality: str = "orig") -> int | None:
    """从 archiver.php 页面解析对应画质档位所需 GP（Free! 返回 0，解析不到返回 None）。"""
    if not archiver_html:
        return None
    quality = normalize_image_quality(image_quality)
    section = ""
    if quality == "resample":
        m_sec = re.search(r"float\s*:\s*right.*", archiver_html, re.IGNORECASE | re.DOTALL)
        section = m_sec.group(0) if m_sec else archiver_html
    else:
        m_sec = re.search(
            r"float\s*:\s*left.*?(?=float\s*:\s*right|$)",
            archiver_html,
            re.IGNORECASE | re.DOTALL,
        )
        section = m_sec.group(0) if m_sec else archiver_html

    m_gp = _GP_COST_RE.search(section)
    if not m_gp:
        return None
    if m_gp.group(2):
        return 0
    num_str = (m_gp.group(1) or "").replace(",", "").strip()
    if num_str.isdigit():
        return int(num_str)
    return None


def parse_archive_download_url(archiver_html: str, *, base_url: str = "https://e-hentai.org") -> str:
    """从 archiver.php 提交后的响应 HTML 中提取带 ?start=1 的压缩包直链。"""
    if _has_insufficient_gp_marker(archiver_html):
        raise EHGpInsufficientError("账号 GP 或下载流量不足，无法生成压缩包链接")
    check_eh_page_health(archiver_html)

    m_loc = _DOC_LOCATION_RE.search(archiver_html)
    if m_loc:
        raw = m_loc.group(1).strip()
        if raw:
            return _build_start_download_url(urljoin(base_url, raw))

    m_cont = _CONTINUE_LINK_RE.search(archiver_html)
    if m_cont:
        raw = m_cont.group(1).strip()
        if raw:
            return _build_start_download_url(urljoin(base_url, raw))

    m_href = _ARCHIVE_HREF_RE.search(archiver_html)
    if m_href:
        raw = m_href.group(1).strip()
        if raw:
            return _build_start_download_url(raw)

    snippet = _summarize_html_snippet(archiver_html)
    detail = f" ({snippet})" if snippet else ""
    raise EHArchiveDownloadError(f"archiver.php 响应中未找到压缩包下载链接{detail}")


async def fetch_archiver_key(
    spider: Any,
    gid: int | str,
    token: str,
    *,
    existing_key: str = "",
) -> str:
    """可选获取图集 archiver_key：现代 EHentai 已不再强依赖此字段，缺失时保守返回空串。"""
    key = str(existing_key or "").strip()
    if key:
        return key

    api_url = f"{spider.base_url.rstrip('/')}/api.php"
    headers = {
        **spider._eh_headers(),
        "Origin": spider.base_url.rstrip("/"),
        "Content-Type": "application/json",
    }
    body = {"method": "gdata", "gidlist": [[int(gid), str(token)]], "namespace": 1}
    req = spider.downloader.build_request("POST", api_url, headers=headers, json=body)
    resp = await spider.downloader.send(req, follow_redirects=False)
    ctype = resp.headers.get("content-type", "")
    text = resp.text
    if resp.status_code != 200:
        check_eh_page_health(text, status_code=resp.status_code, content_type=ctype)
        return ""

    try:
        payload = resp.json()
    except Exception as ex:
        check_eh_page_health(text, status_code=resp.status_code, content_type=ctype)
        raise EHBanError("api.php 返回非 JSON 响应，IP 可能已被 EHentai 临时封锁") from ex

    glist = payload.get("gmetadata") if isinstance(payload, dict) else None
    if not isinstance(glist, list) or not glist or not isinstance(glist[0], dict):
        return ""
    meta = glist[0]
    if meta.get("error"):
        raise EHArchiveDownloadError(f"api.php 返回错误 (gid={gid}): {meta.get('error')}")
    return str(meta.get("archiver_key") or "").strip()


async def _post_archiver(
    spider: Any,
    gid: int | str,
    token: str,
    archiver_key: str,
    form_data: dict[str, str],
    *,
    archiver_url: str = "",
) -> str:
    """向 archiver.php 发送表单请求（显式关闭自动重定向，以准确捕获 302 无 GP 信号）。"""
    url = resolve_archiver_url(
        spider.base_url,
        gid,
        token,
        existing_url=archiver_url,
        existing_key=archiver_key,
    )
    headers = {
        **spider._eh_headers(),
        "Origin": spider.base_url.rstrip("/"),
        "Referer": url,
    }
    req = spider.downloader.build_request("POST", url, headers=headers, data=form_data)
    resp = await spider.downloader.send(req, follow_redirects=False)
    ctype = resp.headers.get("content-type", "")
    text = resp.text

    if resp.status_code == 200:
        return text
    if resp.status_code in (301, 302, 303, 307, 308):
        loc = str(resp.headers.get("location") or "").lower()
        if any(mk in loc for mk in _LOGIN_REDIRECT_MARKERS):
            raise EHAuthError("EHentai 登录态已失效，请在核心配置中重新同步 Cookies")
        raise EHGpInsufficientError("账号无足够 GP 或下载流量，无法下载压缩包")

    check_eh_page_health(text, status_code=resp.status_code, content_type=ctype)
    raise EHArchiveDownloadError(f"archiver.php 请求异常 HTTP {resp.status_code} (gid={gid})")


async def fetch_required_gp(
    spider: Any,
    gid: int | str,
    token: str,
    archiver_key: str = "",
    *,
    image_quality: str = "orig",
    archiver_url: str = "",
) -> int | None:
    """查询指定画质档位下载所需 GP（仅用于日志与前置提示，页面布局变动时保守返回 None）。"""
    html_text = await _post_archiver(
        spider,
        gid,
        token,
        archiver_key,
        {},
        archiver_url=archiver_url,
    )
    if _has_insufficient_gp_marker(html_text):
        raise EHGpInsufficientError("账号 GP 或下载流量不足，无法下载压缩包")
    check_eh_page_health(html_text)
    return parse_required_gp(html_text, image_quality=image_quality)


async def request_archive_download_url(
    spider: Any,
    gid: int | str,
    token: str,
    archiver_key: str = "",
    *,
    image_quality: str = "orig",
    archiver_url: str = "",
) -> str:
    """按指定画质档位（orig / resample）向 archiver.php 申请压缩包直链。"""
    quality = normalize_image_quality(image_quality)
    form_data = _ARCHIVE_FORM_MAP[quality]
    html_text = await _post_archiver(
        spider,
        gid,
        token,
        archiver_key,
        form_data,
        archiver_url=archiver_url,
    )
    return parse_archive_download_url(html_text, base_url=spider.base_url)


async def invalidate_archive_session(
    spider: Any,
    gid: int | str,
    token: str,
    archiver_key: str = "",
    *,
    archiver_url: str = "",
) -> bool:
    """下载完成或清理时 best-effort 销毁远端 Archiver 下载会话（不抛出致命异常）。"""
    try:
        await _post_archiver(
            spider,
            gid,
            token,
            archiver_key,
            {"invalidate_sessions": "1"},
            archiver_url=archiver_url,
        )
        return True
    except asyncio.CancelledError:
        raise
    except Exception:
        return False


def _natural_member_sort_key(member_name: str) -> tuple[list[tuple[int, int | str]], str]:
    norm = member_name.replace("\\", "/")
    base = posixpath.basename(norm)
    parts: list[tuple[int, int | str]] = []
    for seg in _NAT_SPLIT_RE.split(base.lower()):
        if not seg:
            continue
        if seg.isdigit():
            parts.append((0, int(seg)))
        else:
            parts.append((1, seg))
    return parts, norm.lower()


def _is_safe_image_member(info: zipfile.ZipInfo) -> str | None:
    """校验 ZIP 条目合法性（防 Zip Slip、跳过目录/__MACOSX/隐藏文件与非媒体文件），返回小写扩展名。"""
    if info.is_dir() or info.file_size <= 0:
        return None
    raw_name = str(info.filename or "").replace("\\", "/")
    if not raw_name or raw_name.startswith("/"):
        return None
    segments = [seg for seg in raw_name.split("/") if seg]
    if not segments:
        return None
    if any(seg in (".", "..") or seg == "__MACOSX" or seg.startswith(".") for seg in segments):
        return None
    # 防止 Windows 盘符注入（如 C:/foo.jpg）
    if ":" in segments[0]:
        return None

    base = segments[-1]
    media_kind = classify_media_ext(base)
    if media_kind not in ("image", "gif"):
        return None
    ext = os.path.splitext(base)[1].lower()
    if ext == ".jfif":
        ext = ".jpg"
    return ext


def _scan_existing_page_files(abs_gal_dir: str) -> dict[int, list[str]]:
    by_pnum: dict[int, list[str]] = {}
    if not os.path.isdir(abs_gal_dir):
        return by_pnum
    for fn in os.listdir(abs_gal_dir):
        m = _PAGE_FILE_RE.match(fn)
        if not m:
            continue
        fp = os.path.join(abs_gal_dir, fn)
        if os.path.isfile(fp):
            by_pnum.setdefault(int(m.group(1)), []).append(fp)
    return by_pnum


def extract_archive_to_gallery_dir(
    zip_path: str,
    abs_gal_dir: str,
    *,
    pad_width: int = 3,
) -> list[tuple[int, str, int]]:
    """
    安全校验并解压压缩包内的图片到图集目录（同步函数，应通过 asyncio.to_thread 调用）：
    - 校验合法 ZIP 并自然排序全部有效图片
    - 流式写 .extract_*.tmp 后原子 os.replace 为 {pnum:0{pad_width}d}{ext}
    - 若目标页号已有旧异扩展名文件，替换成功后清理旧文件避免重复页
    """
    if not os.path.isfile(zip_path) or os.path.getsize(zip_path) <= 0:
        raise EHArchiveDownloadError("压缩包文件缺失或为空")
    if not zipfile.is_zipfile(zip_path):
        raise EHArchiveDownloadError("下载的文件不是有效的 ZIP 压缩包")

    os.makedirs(abs_gal_dir, exist_ok=True)
    existing_by_pnum = _scan_existing_page_files(abs_gal_dir)
    extracted: list[tuple[int, str, int]] = []
    temp_files: list[str] = []

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            candidates: list[tuple[zipfile.ZipInfo, str]] = []
            for info in zf.infolist():
                ext = _is_safe_image_member(info)
                if ext is not None:
                    candidates.append((info, ext))

            if not candidates:
                raise EHArchiveDownloadError("压缩包中未包含有效图片文件")

            candidates.sort(key=lambda pair: _natural_member_sort_key(pair[0].filename))
            eff_pad = max(int(pad_width or 3), 4 if len(candidates) >= 1000 else 3)

            for pnum, (info, ext) in enumerate(candidates, start=1):
                target_name = f"{pnum:0{eff_pad}d}{ext}"
                target_path = os.path.join(abs_gal_dir, target_name)
                tmp_path = os.path.join(abs_gal_dir, f".extract_{pnum}_{os.getpid()}.tmp")
                temp_files.append(tmp_path)

                written = 0
                with zf.open(info, "r") as src, open(tmp_path, "wb") as dst:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        dst.write(chunk)
                        written += len(chunk)

                if written <= 0:
                    raise EHArchiveDownloadError(f"压缩包内第 {pnum} 页 ({info.filename}) 为空文件")

                os.replace(tmp_path, target_path)
                temp_files.pop()

                for old_fp in existing_by_pnum.get(pnum, ()):
                    if os.path.abspath(old_fp) != os.path.abspath(target_path):
                        try:
                            os.remove(old_fp)
                        except OSError:
                            pass

                extracted.append((pnum, target_path, written))
    except zipfile.BadZipFile as ex:
        raise EHArchiveDownloadError(f"压缩包已损坏无法解压: {ex}") from ex
    finally:
        for tp in temp_files:
            if os.path.exists(tp):
                try:
                    os.remove(tp)
                except OSError:
                    pass

    return extracted


def _inspect_non_zip_file_error(file_path: str, content_type: str, status_code: int) -> None:
    """当压缩包接口返回 200 但实际为文本/HTML 错误页时，识别封禁/GP不足/会话失效原因。"""
    snippet = ""
    try:
        with open(file_path, "rb") as f:
            snippet = f.read(4096).decode("utf-8", errors="ignore")
    except OSError:
        snippet = ""

    if snippet:
        if _has_insufficient_gp_marker(snippet):
            raise EHGpInsufficientError("账号 GP 或下载流量不足，无法下载压缩包")
        check_eh_page_health(snippet, status_code=status_code, content_type=content_type)
        low = snippet.lower()
        if "expired" in low or "invalid" in low:
            raise EHArchiveDownloadError("压缩包下载链接已过期或无效")

    raise EHArchiveDownloadError(f"压缩包下载返回了非 ZIP 内容 (Content-Type: {content_type or 'unknown'})")


def _cleanup_archive_temp_files(zip_tmp_path: str) -> None:
    if os.path.exists(zip_tmp_path):
        try:
            os.remove(zip_tmp_path)
        except OSError:
            pass
    # 清理可能残留的同名 .part 文件
    parent = os.path.dirname(zip_tmp_path)
    base = os.path.basename(zip_tmp_path)
    if parent and os.path.isdir(parent):
        prefix = f"{base}."
        for fn in os.listdir(parent):
            if fn.startswith(prefix) and fn.endswith(".part"):
                try:
                    os.remove(os.path.join(parent, fn))
                except OSError:
                    pass


async def download_gallery_archive(
    spider: Any,
    *,
    gid: str,
    token: str,
    abs_gal_dir: str,
    pad_width: int = 3,
    archiver_url: str = "",
    archiver_key: str = "",
    image_quality: str = "orig",
) -> ArchiveDownloadResult:
    """
    完整执行单本图集的 GP 压缩包下载与解压：
    1. 解析 archiver.php 入口地址（优先复用图集页内嵌链接，不强依赖已废除的 archiver_key）
    2. 查询所需 GP 并按所选画质档位（orig / resample）获取压缩包直链
    3. 立即流式断点续传下载至 .archive_{gid}.zip（不向第三方 H@H 归档节点发送站内 Cookies）
    4. 校验并后台线程解压为标准页码文件
    5. finally 强制清理临时压缩包，并在非取消场景下 best-effort 销毁远端归档会话
    """
    quality = normalize_image_quality(image_quality)
    q_label = _quality_label(quality)

    resolved_url = resolve_archiver_url(
        spider.base_url,
        gid,
        token,
        existing_url=archiver_url,
        existing_key=archiver_key,
    )
    required_gp = await fetch_required_gp(
        spider,
        gid,
        token,
        archiver_key,
        image_quality=quality,
        archiver_url=resolved_url,
    )
    gp_desc = (
        "免费"
        if required_gp == 0
        else (f"{required_gp} GP" if required_gp is not None else "未知 GP")
    )

    download_url = await request_archive_download_url(
        spider,
        gid,
        token,
        archiver_key,
        image_quality=quality,
        archiver_url=resolved_url,
    )
    logger.info("EHentai", "archive", f"图集 {gid} 已获取{q_label}压缩包直链 (预计消耗 {gp_desc})，开始流式下载")

    os.makedirs(abs_gal_dir, exist_ok=True)
    zip_tmp_path = os.path.join(abs_gal_dir, f".archive_{gid}.zip")
    cancelled = False

    try:
        # 归档直链已含一次性签名 Token，不附带站内 Cookies，避免凭据泄露给第三方 H@H 节点
        dl_headers = {"Referer": resolved_url}
        req = spider.downloader.build_request("GET", download_url, headers=dl_headers)
        resp, written = await spider.downloader.download_to_file(
            req,
            zip_tmp_path,
            follow_redirects=True,
        )
        ctype = str(resp.headers.get("content-type") or "").lower()
        if resp.status_code != 200 or written <= 0:
            raise EHArchiveDownloadError(f"压缩包流式下载失败 (HTTP {resp.status_code}, bytes={written})")

        if ctype.startswith(("text/html", "text/plain")) or not zipfile.is_zipfile(zip_tmp_path):
            _inspect_non_zip_file_error(zip_tmp_path, ctype, resp.status_code)

        extracted = await asyncio.to_thread(
            extract_archive_to_gallery_dir,
            zip_tmp_path,
            abs_gal_dir,
            pad_width=pad_width,
        )
        return ArchiveDownloadResult(
            extracted_pages=extracted,
            download_url=download_url,
            required_gp=required_gp,
            archive_bytes=written,
            image_quality=quality,
        )
    except asyncio.CancelledError:
        cancelled = True
        raise
    except (EHGpInsufficientError, EHBanError, EHAuthError, EHQuotaExhaustedError, EHArchiveDownloadError):
        raise
    except Exception as ex:
        raise EHArchiveDownloadError(f"压缩包下载或解压异常: {ex}") from ex
    finally:
        _cleanup_archive_temp_files(zip_tmp_path)
        if not cancelled:
            await invalidate_archive_session(
                spider,
                gid,
                token,
                archiver_key,
                archiver_url=resolved_url,
            )
