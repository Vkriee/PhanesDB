"""离线测试与故障注入回归：EHentai GP 压缩包下载、画质档位（原图/压缩图）与无 GP 降级/跳过策略。"""

from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import unittest
import zipfile
from typing import Any

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _make_favorites_html(galleries: list[tuple[str, str, str]]) -> str:
    links = "\n".join(
        f'<a href="https://e-hentai.org/g/{gid}/{tok}/"><div class="glink">{title}</div></a>'
        for gid, tok, title in galleries
    )
    return f"""
    <html><body>
      <div class="fp" onclick="document.location='https://e-hentai.org/favorites.php?favcat=0'">
        <div>0</div><div>FavZero</div>
      </div>
      {links}
    </body></html>
    """


def _make_gallery_html(
    gid: str,
    token: str,
    title: str,
    page_nums: list[int],
    *,
    total_pages: int,
    archiver_key: str = "99999--deadbeef0123",
    next_url: str = "",
) -> str:
    thumbs = "\n".join(
        f'<a href="https://e-hentai.org/s/aa{p:04x}/{gid}-{p}">Page {p}</a>'
        for p in page_nums
    )
    arch_link = (
        f"""<a href="#" onclick="return popUp('https://e-hentai.org/archiver.php?gid={gid}&amp;token={token}&amp;or={archiver_key}',480,320)">Archive Download</a>"""
        if archiver_key
        else ""
    )
    next_cell = f'<td><a href="{next_url}">&gt;</a></td>' if next_url else "<td>&gt;</td>"
    return f"""
    <html><body>
      <h1 id="gn">{title}</h1>
      <h1 id="gj">{title} JP</h1>
      <div id="gdc"><div class="cs">Doujinshi</div></div>
      <div id="gdn"><a href="#">uploader1</a></div>
      <div id="gdd">
        <table>
          <tr><td class="gdt1">Posted:</td><td class="gdt2">2025-05-01 12:00</td></tr>
          <tr><td class="gdt1">Length:</td><td class="gdt2">{total_pages} pages</td></tr>
        </table>
      </div>
      <div id="gd5">{arch_link}</div>
      <div id="taglist">
        <table>
          <tr><td class="tc">artist:</td><td><a href="#">demo_artist</a></td></tr>
        </table>
      </div>
      <div id="gdt">{thumbs}</div>
      <table class="ptt"><tr><td>1</td>{next_cell}</tr></table>
    </body></html>
    """


def _build_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


class _FakeRequest:
    def __init__(self, method: str, url: str, headers: dict[str, str] | None = None, data=None, json_body=None):
        self.method = method
        self.url = url
        self.headers = dict(headers or {})
        self.data = data
        self.json_body = json_body


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        text: str = "",
        headers: dict[str, str] | None = None,
        json_data: Any = None,
    ):
        self.status_code = status_code
        self.text = text
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self._json_data = json_data

    def json(self) -> Any:
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.text)


class _FakeDownloader:
    """离线模拟 core.creeper.Downloader，记录每次请求方法、参数、headers 与 follow_redirects。"""

    def __init__(self, *, send_handler=None, download_handler=None):
        self.send_handler = send_handler
        self.download_handler = download_handler
        self.sent_requests: list[tuple[_FakeRequest, Any]] = []
        self.download_requests: list[tuple[_FakeRequest, str, Any]] = []

    def build_request(self, method: str, url: str, *, headers=None, data=None, json=None):
        return _FakeRequest(method, url, headers=headers, data=data, json_body=json)

    async def send(self, req: _FakeRequest, *, follow_redirects=True):
        self.sent_requests.append((req, follow_redirects))
        if self.send_handler is None:
            raise AssertionError(f"Unexpected send: {req.method} {req.url}")
        return await self.send_handler(req, follow_redirects)

    async def download_to_file(self, req: _FakeRequest, save_path: str, *, follow_redirects=True):
        self.download_requests.append((req, save_path, follow_redirects))
        if self.download_handler is None:
            raise AssertionError(f"Unexpected download_to_file: {req.url}")
        return await self.download_handler(req, save_path, follow_redirects)


class TestEHentaiGpArchiveConfigAndParser(unittest.TestCase):
    def test_default_config_schema_and_normalization(self):
        from plugins.ehentai.core_hooks import normalize_config

        with open(os.path.join(PROJECT_ROOT, "plugins", "ehentai", "default_config.json"), "r", encoding="utf-8") as f:
            default_cfg = json.load(f)
        with open(os.path.join(PROJECT_ROOT, "plugins", "ehentai", "config_schema.json"), "r", encoding="utf-8") as f:
            schema = json.load(f)

        self.assertFalse(default_cfg["crawler"]["use_gp_archive"])
        self.assertEqual(default_cfg["crawler"]["image_quality"], "orig")
        self.assertTrue(default_cfg["crawler"]["allow_quality_downgrade"])

        core_page = next(p for p in schema["pages"] if p["id"] == "core")
        fields_by_key = {
            fld["key"]: fld
            for sec in core_page["sections"]
            for fld in sec.get("fields", [])
        }
        self.assertIn("crawler.use_gp_archive", fields_by_key)
        self.assertEqual(fields_by_key["crawler.use_gp_archive"]["type"], "boolean")
        self.assertIn("crawler.image_quality", fields_by_key)
        self.assertEqual(fields_by_key["crawler.image_quality"]["type"], "segmented")
        self.assertEqual(
            [o["value"] for o in fields_by_key["crawler.image_quality"]["options"]],
            ["orig", "resample"],
        )
        self.assertIn("crawler.allow_quality_downgrade", fields_by_key)
        self.assertEqual(fields_by_key["crawler.allow_quality_downgrade"]["type"], "boolean")

        normalized = normalize_config(
            {
                "crawler": {
                    "use_gp_archive": 1,
                    "image_quality": "INVALID",
                    "allow_quality_downgrade": 0,
                }
            },
            default_cfg,
        )
        self.assertTrue(normalized["crawler"]["use_gp_archive"])
        self.assertEqual(normalized["crawler"]["image_quality"], "orig")
        self.assertFalse(normalized["crawler"]["allow_quality_downgrade"])

        normalized_res = normalize_config(
            {"crawler": {"image_quality": "resample"}},
            default_cfg,
        )
        self.assertEqual(normalized_res["crawler"]["image_quality"], "resample")

    def test_parse_gallery_archiver_key_and_gp_costs(self):
        from plugins.ehentai.archiver import parse_archive_download_url, parse_required_gp
        from plugins.ehentai.parser import parse_gallery_page

        html_gal = _make_gallery_html(
            "30001",
            "abcd1234",
            "Test Gallery",
            [1, 2],
            total_pages=2,
            archiver_key="30001--key98765",
        )
        parsed = parse_gallery_page(html_gal, "https://e-hentai.org")
        self.assertEqual(parsed["archiver_key"], "30001--key98765")
        self.assertEqual(
            parsed["archiver_url"],
            "https://e-hentai.org/archiver.php?gid=30001&token=abcd1234&or=30001--key98765",
        )

        # 现代 EHentai 图集页不含 &or= 参数
        html_modern = (
            '<html><body><h1 id="gn">Modern</h1>'
            '<div id="gd5"><a onclick="return popUp(\'https://e-hentai.org/archiver.php?gid=4408926&amp;token=abcd1234\',480,320)">Archive</a></div>'
            "</body></html>"
        )
        parsed_modern = parse_gallery_page(html_modern, "https://e-hentai.org")
        self.assertEqual(
            parsed_modern["archiver_url"],
            "https://e-hentai.org/archiver.php?gid=4408926&token=abcd1234",
        )
        self.assertEqual(parsed_modern["archiver_key"], "")

        archiver_html = """
        <div style="float:left">
          <p>Original Archive</p>
          <div><strong>1,250 GP</strong></div>
        </div>
        <div style="float:right">
          <p>Resample Archive</p>
          <div><strong>Free!</strong></div>
        </div>
        """
        self.assertEqual(parse_required_gp(archiver_html, "orig"), 1250)
        self.assertEqual(parse_required_gp(archiver_html, "resample"), 0)

        dl_html = '<script>document.location = "https://hath.example/archive/30001/tok123";</script>'
        self.assertEqual(
            parse_archive_download_url(dl_html),
            "https://hath.example/archive/30001/tok123?start=1",
        )
        dl_html_qs = '<script>document.location = "https://hath.example/archive/30001/tok123?foo=bar";</script>'
        self.assertEqual(
            parse_archive_download_url(dl_html_qs),
            "https://hath.example/archive/30001/tok123?foo=bar&start=1",
        )
        dl_html_auto = '<script>document.location = "https://hath.example/archive/30001/tok123?autostart=1";</script>'
        self.assertEqual(
            parse_archive_download_url(dl_html_auto),
            "https://hath.example/archive/30001/tok123?autostart=1&start=1",
        )


class TestEHentaiGpArchiveWorkflow(unittest.TestCase):
    def test_gp_archive_resample_and_orig_download_and_safe_extract(self):
        """验证画质档位透传（resample 与 orig）、Zip Slip 防护、自然排序、无 Cookie 透传与临时包清理。"""
        from plugins.ehentai import spider as eh_spider

        for quality, expected_dltype, expected_dlcheck in (
            ("orig", "org", "Download Original Archive"),
            ("resample", "res", "Download Resample Archive"),
        ):
            with self.subTest(quality=quality), tempfile.TemporaryDirectory() as tmp:
                lib_dir = os.path.join(tmp, "eh_lib")
                db_path = os.path.join(tmp, "ehentai.db")
                os.makedirs(lib_dir, exist_ok=True)

                # 预置一个旧 001.png，验证解压新 001.jpg 时自动清理旧异扩展名页文件
                gal_dir = os.path.join(lib_dir, "0_FavZero", "Archive Test(40001)")
                os.makedirs(gal_dir, exist_ok=True)
                old_p1 = os.path.join(gal_dir, "001.png")
                with open(old_p1, "wb") as f:
                    f.write(b"stale-p1")

                zip_bytes = _build_zip_bytes(
                    {
                        "page_10.png": b"PNGDATA_10",
                        "page_2.jpg": b"JPGDATA_02",
                        "page_1.jpg": b"JPGDATA_01",
                        "__MACOSX/._page_1.jpg": b"JUNK",
                        "../escape.jpg": b"EVIL",
                        "readme.txt": b"NOTES",
                    }
                )

                async def _send_handler(req: _FakeRequest, follow_redirects: Any):
                    self.assertFalse(follow_redirects)
                    if "archiver.php" in req.url:
                        if req.data == {}:
                            return _FakeResponse(
                                200,
                                '<div style="float:left"><strong>500 GP</strong></div>'
                                '<div style="float:right"><strong>120 GP</strong></div>',
                            )
                        if req.data == {"invalidate_sessions": "1"}:
                            return _FakeResponse(200, "invalidated")
                        self.assertEqual(req.data["dltype"], expected_dltype)
                        self.assertEqual(req.data["dlcheck"], expected_dlcheck)
                        return _FakeResponse(
                            200,
                            '<script>document.location = "https://hath.example/archive/40001/dlkey";</script>',
                        )
                    raise AssertionError(f"Unexpected send: {req.url}")

                async def _download_handler(req: _FakeRequest, save_path: str, follow_redirects: Any):
                    self.assertTrue(follow_redirects)
                    self.assertEqual(req.url, "https://hath.example/archive/40001/dlkey?start=1")
                    # 严禁向第三方 H@H 归档节点发送站内 Cookie
                    self.assertNotIn("Cookie", req.headers)
                    self.assertNotIn("cookie", req.headers)
                    with open(save_path, "wb") as f:
                        f.write(zip_bytes)
                    return _FakeResponse(200, headers={"content-type": "application/zip"}), len(zip_bytes)

                dl = _FakeDownloader(send_handler=_send_handler, download_handler=_download_handler)
                cfg = {
                    "paths": {"library_path": lib_dir},
                    "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=secret"},
                    "crawler": {
                        "favcats": [0],
                        "use_exhentai": False,
                        "use_gp_archive": True,
                        "image_quality": quality,
                        "allow_quality_downgrade": False,
                    },
                }
                sp = eh_spider.EHentaiFavoritesSpider(cfg=cfg, db_path=db_path, downloader=dl, mode="update")
                fetched_html_urls: list[str] = []

                async def _fake_fetch_html(url: str) -> str:
                    fetched_html_urls.append(url)
                    if "favorites.php" in url:
                        return _make_favorites_html([("40001", "aaaa1111", "Archive Test")])
                    if "/g/40001/" in url and "?p=1" not in url:
                        return _make_gallery_html(
                            "40001",
                            "aaaa1111",
                            "Archive Test",
                            [1, 2],
                            total_pages=3,
                            archiver_key="40001--archkey",
                            next_url="https://e-hentai.org/g/40001/aaaa1111/?p=1",
                        )
                    raise AssertionError(f"Should not paginate gallery HTML on archive success: {url}")

                emitted_works: list[dict] = []

                def _capture(ev_type: str, payload: dict) -> None:
                    if ev_type == "works_batch":
                        emitted_works.extend(payload.get("items") or [])

                sp._fetch_html = _fake_fetch_html
                eh_spider.set_event_emitter(_capture)
                try:
                    asyncio.run(sp._run())
                finally:
                    eh_spider.set_event_emitter(None)

                # 未触发 ?p=1 分页抓取，且触发了 invalidate_sessions=1 清理远端会话
                self.assertFalse(any("?p=1" in u for u in fetched_html_urls))
                self.assertTrue(any(r.data == {"invalidate_sessions": "1"} for r, _ in dl.sent_requests))

                # 校验自然排序结果、旧异扩展名文件清理、Zip Slip 防护与临时 zip 删除
                files = sorted(os.listdir(gal_dir))
                self.assertEqual(files, ["001.jpg", "002.jpg", "003.png"])
                self.assertFalse(os.path.exists(os.path.join(os.path.dirname(gal_dir), "escape.jpg")))
                with open(os.path.join(gal_dir, "001.jpg"), "rb") as f:
                    self.assertEqual(f.read(), b"JPGDATA_01")
                with open(os.path.join(gal_dir, "002.jpg"), "rb") as f:
                    self.assertEqual(f.read(), b"JPGDATA_02")
                with open(os.path.join(gal_dir, "003.png"), "rb") as f:
                    self.assertEqual(f.read(), b"PNGDATA_10")

                self.assertEqual(len(emitted_works), 1)
                self.assertTrue(emitted_works[0]["extra_metadata"]["download_completed"])
                self.assertEqual(len(emitted_works[0]["media_files"]), 3)

    def test_keyless_modern_archiver_url_works_without_api_php(self):
        """现代 EHentai 不再提供 archiver_key(&or=) 时，直接以 archiver.php?gid=...&token=... 下载并销毁会话。"""
        from plugins.ehentai import spider as eh_spider
        from plugins.ehentai.archiver import fetch_archiver_key

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "eh_lib")
            db_path = os.path.join(tmp, "ehentai.db")
            os.makedirs(lib_dir, exist_ok=True)
            zip_bytes = _build_zip_bytes({"01.jpg": b"IMG1"})

            invalidated = False

            async def _send_handler(req: _FakeRequest, follow_redirects: Any):
                nonlocal invalidated
                if req.url.endswith("/api.php"):
                    return _FakeResponse(
                        200,
                        json_data={"gmetadata": [{"gid": 4408926, "token": "bbbb2222"}]},
                    )
                if "archiver.php" in req.url:
                    self.assertEqual(req.url, "https://e-hentai.org/archiver.php?gid=4408926&token=bbbb2222")
                    if req.data == {}:
                        return _FakeResponse(200, '<div style="float:left"><strong>Free!</strong></div>')
                    if req.data == {"invalidate_sessions": "1"}:
                        invalidated = True
                        return _FakeResponse(200, "ok")
                    return _FakeResponse(
                        200,
                        '<script>document.location = "https://hath.example/archive/4408926/k";</script>',
                    )
                raise AssertionError(f"Unexpected send: {req.url}")

            async def _download_handler(req: _FakeRequest, save_path: str, follow_redirects: Any):
                with open(save_path, "wb") as f:
                    f.write(zip_bytes)
                return _FakeResponse(200, headers={"content-type": "application/zip"}), len(zip_bytes)

            dl = _FakeDownloader(send_handler=_send_handler, download_handler=_download_handler)
            cfg = {
                "paths": {"library_path": lib_dir},
                "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=secret"},
                "crawler": {
                    "favcats": [0],
                    "use_gp_archive": True,
                    "image_quality": "orig",
                    "allow_quality_downgrade": False,
                },
            }
            sp = eh_spider.EHentaiFavoritesSpider(cfg=cfg, db_path=db_path, downloader=dl, mode="update")

            async def _fake_fetch_html(url: str) -> str:
                if "favorites.php" in url:
                    return _make_favorites_html([("4408926", "bbbb2222", "Modern Keyless Gallery")])
                return _make_gallery_html(
                    "4408926",
                    "bbbb2222",
                    "Modern Keyless Gallery",
                    [1],
                    total_pages=1,
                    archiver_key="",
                )

            sp._fetch_html = _fake_fetch_html
            asyncio.run(sp._run())
            self.assertEqual(sp.stats["downloaded"], 1)
            self.assertTrue(invalidated)
            # 主流程未调用多余的 api.php
            self.assertFalse(any(r.url.endswith("/api.php") for r, _ in dl.sent_requests))

            # 单独调用 fetch_archiver_key 遇无 archiver_key 的 gmetadata 应保守返回空串而非抛错
            key = asyncio.run(fetch_archiver_key(sp, "4408926", "bbbb2222"))
            self.assertEqual(key, "")

    def test_no_gp_downgrade_allowed_falls_back_to_web_pages(self):
        """无 GP（archiver.php 返回 302）且允许画质降级时，自动补全分页并降级抓取网页图片链接。"""
        from plugins.ehentai import spider as eh_spider

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "eh_lib")
            db_path = os.path.join(tmp, "ehentai.db")
            os.makedirs(lib_dir, exist_ok=True)

            async def _send_handler(req: _FakeRequest, follow_redirects: Any):
                self.assertFalse(follow_redirects)
                if "archiver.php" in req.url:
                    return _FakeResponse(302, "", headers={"location": "https://e-hentai.org/g/40003/cccc3333/"})
                raise AssertionError(f"Unexpected send: {req.url}")

            dl = _FakeDownloader(send_handler=_send_handler)
            cfg = {
                "paths": {"library_path": lib_dir},
                "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=secret"},
                "crawler": {
                    "favcats": [0],
                    "use_gp_archive": True,
                    "image_quality": "orig",
                    "allow_quality_downgrade": True,
                },
            }
            sp = eh_spider.EHentaiFavoritesSpider(cfg=cfg, db_path=db_path, downloader=dl, mode="update")

            async def _fake_fetch_html(url: str) -> str:
                if "favorites.php" in url:
                    return _make_favorites_html([("40003", "cccc3333", "Fallback Gallery")])
                if "?p=1" in url:
                    return _make_gallery_html("40003", "cccc3333", "Fallback Gallery", [2], total_pages=2)
                return _make_gallery_html(
                    "40003",
                    "cccc3333",
                    "Fallback Gallery",
                    [1],
                    total_pages=2,
                    next_url="https://e-hentai.org/g/40003/cccc3333/?p=1",
                )

            web_pages_downloaded: list[int] = []

            async def _fake_dl_page(gid: str, pnum: int, pad_width: int, viewer_url: str, abs_gal_dir: str):
                web_pages_downloaded.append(pnum)
                fp = os.path.join(abs_gal_dir, f"{pnum:0{pad_width}d}.jpg")
                with open(fp, "wb") as f:
                    f.write(b"web-img")
                return fp, 7, f"https://cdn.example/{gid}/{pnum}.jpg"

            emitted: list[dict] = []
            sp._fetch_html = _fake_fetch_html
            sp._download_single_page = _fake_dl_page
            eh_spider.set_event_emitter(lambda t, p: emitted.extend(p.get("items") or []) if t == "works_batch" else None)
            try:
                asyncio.run(sp._run())
            finally:
                eh_spider.set_event_emitter(None)

            self.assertEqual(web_pages_downloaded, [1, 2])
            self.assertEqual(len(emitted), 1)
            self.assertTrue(emitted[0]["extra_metadata"]["download_completed"])

    def test_no_gp_downgrade_disallowed_skips_without_empty_dir(self):
        """无 GP（200 返回 Insufficient funds）且不允许画质降级时，跳过下载且不残留空目录、不标记完成态。"""
        from plugins.ehentai import spider as eh_spider

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "eh_lib")
            db_path = os.path.join(tmp, "ehentai.db")
            os.makedirs(lib_dir, exist_ok=True)

            async def _send_handler(req: _FakeRequest, follow_redirects: Any):
                if "archiver.php" in req.url:
                    return _FakeResponse(200, "<html><body>Insufficient funds for this archive.</body></html>")
                raise AssertionError(f"Unexpected send: {req.url}")

            dl = _FakeDownloader(send_handler=_send_handler)
            cfg = {
                "paths": {"library_path": lib_dir},
                "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=secret"},
                "crawler": {
                    "favcats": [0],
                    "use_gp_archive": True,
                    "image_quality": "resample",
                    "allow_quality_downgrade": False,
                },
            }
            sp = eh_spider.EHentaiFavoritesSpider(cfg=cfg, db_path=db_path, downloader=dl, mode="update")

            async def _fake_fetch_html(url: str) -> str:
                if "favorites.php" in url:
                    return _make_favorites_html([("40004", "dddd4444", "Skip Gallery")])
                return _make_gallery_html("40004", "dddd4444", "Skip Gallery", [1, 2], total_pages=2)

            async def _fail_if_called(*args, **kwargs):
                raise AssertionError("Should not fall back to webpage download when downgrade is disabled")

            emitted: list[dict] = []
            sp._fetch_html = _fake_fetch_html
            sp._download_single_page = _fail_if_called
            eh_spider.set_event_emitter(lambda t, p: emitted.extend(p.get("items") or []) if t == "works_batch" else None)
            try:
                asyncio.run(sp._run())
            finally:
                eh_spider.set_event_emitter(None)

            self.assertEqual(sp.stats["skipped"], 1)
            self.assertEqual(sp.stats["downloaded"], 0)
            self.assertEqual(emitted, [])
            self.assertNotIn("40004", sp._completed_gids)
            self.assertFalse(os.path.exists(os.path.join(lib_dir, "0_FavZero", "Skip Gallery(40004)")))

    def test_local_complete_gallery_reuses_without_spending_gp(self):
        """本地已存在全部页码时直接复用，严禁再次请求 archiver.php 消耗 GP。"""
        from plugins.ehentai import spider as eh_spider

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "eh_lib")
            db_path = os.path.join(tmp, "ehentai.db")
            gal_dir = os.path.join(lib_dir, "0_FavZero", "Already Local(40005)")
            os.makedirs(gal_dir, exist_ok=True)
            for p in (1, 2):
                with open(os.path.join(gal_dir, f"{p:03d}.jpg"), "wb") as f:
                    f.write(b"local-img")

            dl = _FakeDownloader()  # 若发起任何 archiver/api 请求将直接 AssertionError
            cfg = {
                "paths": {"library_path": lib_dir},
                "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=secret"},
                "crawler": {
                    "favcats": [0],
                    "use_gp_archive": True,
                    "image_quality": "orig",
                    "allow_quality_downgrade": False,
                },
            }
            sp = eh_spider.EHentaiFavoritesSpider(cfg=cfg, db_path=db_path, downloader=dl, mode="traverse")

            async def _fake_fetch_html(url: str) -> str:
                if "favorites.php" in url:
                    return _make_favorites_html([("40005", "eeee5555", "Already Local")])
                return _make_gallery_html("40005", "eeee5555", "Already Local", [1, 2], total_pages=2)

            emitted: list[dict] = []
            sp._fetch_html = _fake_fetch_html
            eh_spider.set_event_emitter(lambda t, p: emitted.extend(p.get("items") or []) if t == "works_batch" else None)
            try:
                asyncio.run(sp._run())
            finally:
                eh_spider.set_event_emitter(None)

            self.assertEqual(dl.sent_requests, [])
            self.assertEqual(dl.download_requests, [])
            self.assertEqual(len(emitted), 1)
            self.assertTrue(emitted[0]["extra_metadata"]["download_completed"])


class TestEHentaiGpArchiveFaultInjection(unittest.TestCase):
    def test_fault_html_200_spoofed_archive_cleans_tmp_and_blocks_fake_complete(self):
        """故障注入：归档直链过期返回 HTTP 200 HTML 页时拒绝落盘、清理临时包、不允许降级时绝不写假完成态。"""
        from plugins.ehentai import spider as eh_spider

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "eh_lib")
            db_path = os.path.join(tmp, "ehentai.db")
            os.makedirs(lib_dir, exist_ok=True)

            async def _send_handler(req: _FakeRequest, follow_redirects: Any):
                if req.data == {}:
                    return _FakeResponse(200, '<div style="float:left"><strong>50 GP</strong></div>')
                if req.data == {"invalidate_sessions": "1"}:
                    return _FakeResponse(200, "ok")
                return _FakeResponse(200, '<script>document.location = "https://hath.example/archive/50001/exp";</script>')

            async def _download_handler(req: _FakeRequest, save_path: str, follow_redirects: Any):
                body = b"<html><body>This archive session has expired.</body></html>"
                with open(save_path, "wb") as f:
                    f.write(body)
                return _FakeResponse(200, headers={"content-type": "text/html"}), len(body)

            dl = _FakeDownloader(send_handler=_send_handler, download_handler=_download_handler)
            cfg = {
                "paths": {"library_path": lib_dir},
                "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=secret"},
                "crawler": {
                    "favcats": [0],
                    "use_gp_archive": True,
                    "image_quality": "orig",
                    "allow_quality_downgrade": False,
                },
            }
            sp = eh_spider.EHentaiFavoritesSpider(cfg=cfg, db_path=db_path, downloader=dl, mode="update")

            async def _fake_fetch_html(url: str) -> str:
                if "favorites.php" in url:
                    return _make_favorites_html([("50001", "aaaa9999", "Expired Link")])
                return _make_gallery_html("50001", "aaaa9999", "Expired Link", [1], total_pages=1)

            emitted: list[dict] = []
            sp._fetch_html = _fake_fetch_html
            eh_spider.set_event_emitter(lambda t, p: emitted.extend(p.get("items") or []) if t == "works_batch" else None)
            try:
                asyncio.run(sp._run())
            finally:
                eh_spider.set_event_emitter(None)

            self.assertEqual(sp.stats["failed"], 1)
            self.assertEqual(emitted, [])
            gal_dir = os.path.join(lib_dir, "0_FavZero", "Expired Link(50001)")
            if os.path.isdir(gal_dir):
                self.assertEqual(os.listdir(gal_dir), [])

    def test_fault_stop_cancelled_cleans_zip_and_part_without_hanging(self):
        """故障注入：压缩包流式下载中途收到 STOP (CancelledError) 时清理 .zip 与 .part 且不阻塞网络销毁。"""
        from plugins.ehentai import spider as eh_spider

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "eh_lib")
            db_path = os.path.join(tmp, "ehentai.db")
            os.makedirs(lib_dir, exist_ok=True)
            invalidate_called = False

            async def _send_handler(req: _FakeRequest, follow_redirects: Any):
                nonlocal invalidate_called
                if req.data == {}:
                    return _FakeResponse(200, '<div style="float:left"><strong>50 GP</strong></div>')
                if req.data == {"invalidate_sessions": "1"}:
                    invalidate_called = True
                    return _FakeResponse(200, "ok")
                return _FakeResponse(200, '<script>document.location = "https://hath.example/archive/50002/ok";</script>')

            async def _download_handler(req: _FakeRequest, save_path: str, follow_redirects: Any):
                with open(f"{save_path}.123.part", "wb") as f:
                    f.write(b"partial-bytes")
                raise asyncio.CancelledError()

            dl = _FakeDownloader(send_handler=_send_handler, download_handler=_download_handler)
            cfg = {
                "paths": {"library_path": lib_dir},
                "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=secret"},
                "crawler": {
                    "favcats": [0],
                    "use_gp_archive": True,
                    "image_quality": "orig",
                    "allow_quality_downgrade": True,
                },
            }
            sp = eh_spider.EHentaiFavoritesSpider(cfg=cfg, db_path=db_path, downloader=dl, mode="update")

            async def _fake_fetch_html(url: str) -> str:
                if "favorites.php" in url:
                    return _make_favorites_html([("50002", "bbbb9999", "Cancel Gallery")])
                return _make_gallery_html("50002", "bbbb9999", "Cancel Gallery", [1], total_pages=1)

            sp._fetch_html = _fake_fetch_html
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(sp._run())

            self.assertFalse(invalidate_called)
            gal_dir = os.path.join(lib_dir, "0_FavZero", "Cancel Gallery(50002)")
            self.assertEqual(os.listdir(gal_dir), [])

    def test_fault_login_redirect_aborts_run_instead_of_downgrading(self):
        """故障注入：archiver.php 302 重定向到登录页时应识别为 EHAuthError 中止整轮，严禁误判为无 GP 降级。"""
        from plugins.ehentai import spider as eh_spider

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "eh_lib")
            db_path = os.path.join(tmp, "ehentai.db")
            os.makedirs(lib_dir, exist_ok=True)

            async def _send_handler(req: _FakeRequest, follow_redirects: Any):
                return _FakeResponse(302, "", headers={"location": "https://forums.e-hentai.org/index.php?act=Login"})

            dl = _FakeDownloader(send_handler=_send_handler)
            cfg = {
                "paths": {"library_path": lib_dir},
                "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=expired"},
                "crawler": {
                    "favcats": [0],
                    "use_gp_archive": True,
                    "image_quality": "orig",
                    "allow_quality_downgrade": True,
                },
            }
            sp = eh_spider.EHentaiFavoritesSpider(cfg=cfg, db_path=db_path, downloader=dl, mode="update")
            gallery_fetches: list[str] = []

            async def _fake_fetch_html(url: str) -> str:
                if "favorites.php" in url:
                    return _make_favorites_html(
                        [
                            ("50003", "cccc1111", "Gal One"),
                            ("50004", "dddd2222", "Gal Two"),
                        ]
                    )
                gallery_fetches.append(url)
                return _make_gallery_html("50003", "cccc1111", "Gal One", [1], total_pages=1)

            async def _fail_if_called(*args, **kwargs):
                raise AssertionError("EHAuthError must abort run instead of falling back to webpage download")

            sp._fetch_html = _fake_fetch_html
            sp._download_single_page = _fail_if_called
            asyncio.run(sp._run())

            # 第一本触发 EHAuthError 后立刻中止，不再请求第二本
            self.assertEqual(len(gallery_fetches), 1)
            self.assertEqual(sp.stats["downloaded"], 0)


if __name__ == "__main__":
    unittest.main()
