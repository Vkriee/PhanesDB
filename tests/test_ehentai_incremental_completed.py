"""离线测试：EHentai 遍历模式改名、本地下载完成态持久化、增量跳过与 019 迁移。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _load_migration_019():
    path = os.path.join(PROJECT_ROOT, "tools", "migrations", "019_ehentai_download_completed.py")
    spec = importlib.util.spec_from_file_location("mig_019", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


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


def _make_gallery_html(gid: str, title: str, total_pages: int) -> str:
    thumbs = "\n".join(
        f'<a href="https://e-hentai.org/s/aa{p:04x}/{gid}-{p}">Page {p}</a>'
        for p in range(1, total_pages + 1)
    )
    return f"""
    <html><body>
      <h1 id="gn">{title}</h1>
      <h1 id="gj">{title} JP</h1>
      <div id="gdc"><div class="cs">Doujinshi</div></div>
      <div id="gdn"><a href="#">uploader1</a></div>
      <div id="gdd">
        <table>
          <tr><td class="gdt1">Posted:</td><td class="gdt2">2025-01-01 12:00</td></tr>
          <tr><td class="gdt1">Length:</td><td class="gdt2">{total_pages} pages</td></tr>
        </table>
      </div>
      <div id="taglist">
        <table>
          <tr><td class="tc">artist:</td><td><a href="#">demo_artist</a></td></tr>
        </table>
      </div>
      <div id="gdt">{thumbs}</div>
    </body></html>
    """


class TestEHentaiIncrementalCompleted(unittest.TestCase):
    def test_manifest_modes_renamed(self):
        manifest_path = os.path.join(PROJECT_ROOT, "plugins", "ehentai", "manifest.json")
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        modes = {m["id"]: m["title"] for m in manifest["modes"]}
        self.assertEqual(modes, {"update": "增量模式", "traverse": "遍历模式"})
        self.assertNotIn("全量校验", json.dumps(manifest, ensure_ascii=False))

    def test_incremental_skips_completed_without_fetching_html(self):
        from core.db import MediaDatabase
        from plugins.ehentai import spider as eh_spider
        from plugins.ehentai.gallery_downloader import load_completed_gallery_ids

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "eh_lib")
            db_path = os.path.join(tmp, "ehentai.db")
            os.makedirs(lib_dir, exist_ok=True)

            db = MediaDatabase(db_path)
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "ehentai",
                            "work_id": "10001",
                            "source_url": "https://e-hentai.org/g/10001/aaaa1111/",
                            "creator_handle": "favcat_0",
                            "creator_display_name": "FavZero",
                            "creator_favcat": 0,
                            "creator_favcat_name": "FavZero",
                            "library_root": lib_dir,
                            "folder_rel_path": "0_FavZero",
                            "title": "Done Gallery",
                            "extra_metadata": {
                                "gid": "10001",
                                "total_pages": 2,
                                "download_completed": True,
                            },
                            "media_files": [
                                {"media_index": 0, "rel_path": "0_FavZero/Done Gallery(10001)/001.jpg", "file_size": 100},
                                {"media_index": 1, "rel_path": "0_FavZero/Done Gallery(10001)/002.jpg", "file_size": 100},
                            ],
                        },
                        {
                            "source": "ehentai",
                            "work_id": "10002",
                            "source_url": "https://e-hentai.org/g/10002/bbbb2222/",
                            "creator_handle": "favcat_0",
                            "creator_display_name": "FavZero",
                            "creator_favcat": 0,
                            "creator_favcat_name": "FavZero",
                            "library_root": lib_dir,
                            "folder_rel_path": "0_FavZero",
                            "title": "Partial Gallery",
                            "extra_metadata": {
                                "gid": "10002",
                                "total_pages": 2,
                                "download_completed": False,
                            },
                            "media_files": [
                                {"media_index": 0, "rel_path": "0_FavZero/Partial Gallery(10002)/001.jpg", "file_size": 100},
                            ],
                        },
                    ]
                )
            finally:
                db.close_all()

            self.assertEqual(load_completed_gallery_ids(db_path), {"10001"})

            fetched_urls: list[str] = []
            emitted_works: list[dict] = []

            def _capture_event(ev_type: str, payload: dict) -> None:
                if ev_type == "works_batch":
                    emitted_works.extend(payload.get("items") or [])

            cfg = {
                "paths": {"library_path": lib_dir},
                "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=abc"},
                "crawler": {"favcats": [0], "use_exhentai": False, "max_nl_retries": 0},
            }
            sp = eh_spider.EHentaiFavoritesSpider(
                cfg=cfg,
                db_path=db_path,
                downloader=None,
                mode="update",
            )

            async def _fake_fetch_html(url: str) -> str:
                fetched_urls.append(url)
                if "favorites.php" in url:
                    return _make_favorites_html(
                        [
                            ("10001", "aaaa1111", "Done Gallery"),
                            ("10002", "bbbb2222", "Partial Gallery"),
                            ("10003", "cccc3333", "New Gallery"),
                        ]
                    )
                if "/g/10002/" in url:
                    return _make_gallery_html("10002", "Partial Gallery", 2)
                if "/g/10003/" in url:
                    return _make_gallery_html("10003", "New Gallery", 1)
                raise AssertionError(f"Unexpected HTML fetch: {url}")

            async def _fake_download_page(gid: str, pnum: int, pad_width: int, viewer_url: str, abs_gal_dir: str):
                fp = os.path.join(abs_gal_dir, f"{pnum:0{pad_width}d}.jpg")
                with open(fp, "wb") as f:
                    f.write(b"fake-img-data")
                return fp, 13, f"https://cdn.example/{gid}/{pnum}.jpg"

            sp._fetch_html = _fake_fetch_html
            sp._download_single_page = _fake_download_page
            eh_spider.set_event_emitter(_capture_event)
            try:
                asyncio.run(sp._run())
            finally:
                eh_spider.set_event_emitter(None)

            self.assertFalse(any("/g/10001/" in u for u in fetched_urls))
            self.assertTrue(any("/g/10002/" in u for u in fetched_urls))
            self.assertTrue(any("/g/10003/" in u for u in fetched_urls))
            self.assertEqual(sp.total_galleries, 3)
            self.assertEqual(sp.completed_galleries, 3)

            by_gid = {w["work_id"]: w for w in emitted_works}
            self.assertNotIn("10001", by_gid)
            self.assertTrue(by_gid["10002"]["extra_metadata"]["download_completed"])
            self.assertTrue(by_gid["10003"]["extra_metadata"]["download_completed"])

            db = MediaDatabase(db_path)
            try:
                db.upsert_crawled_works_batch(emitted_works)
            finally:
                db.close_all()

            self.assertEqual(load_completed_gallery_ids(db_path), {"10001", "10002", "10003"})

    def test_partial_failure_stays_incomplete_and_retries(self):
        from core.db import MediaDatabase
        from plugins.ehentai import spider as eh_spider
        from plugins.ehentai.gallery_downloader import load_completed_gallery_ids

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "eh_lib")
            db_path = os.path.join(tmp, "ehentai.db")
            os.makedirs(lib_dir, exist_ok=True)
            cfg = {
                "paths": {"library_path": lib_dir},
                "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=abc"},
                "crawler": {"favcats": [0], "use_exhentai": False, "max_nl_retries": 0},
            }

            fail_page2 = True
            emitted: list[dict] = []

            def _capture(ev_type: str, payload: dict) -> None:
                if ev_type == "works_batch":
                    emitted.extend(payload.get("items") or [])

            def _make_spider():
                sp = eh_spider.EHentaiFavoritesSpider(cfg=cfg, db_path=db_path, downloader=None, mode="update")

                async def _fake_fetch(url: str) -> str:
                    if "favorites.php" in url:
                        return _make_favorites_html([("20001", "dddd4444", "Retry Gallery")])
                    return _make_gallery_html("20001", "Retry Gallery", 2)

                async def _fake_dl(gid: str, pnum: int, pad_width: int, viewer_url: str, abs_gal_dir: str):
                    if fail_page2 and pnum == 2:
                        return None, 0, ""
                    fp = os.path.join(abs_gal_dir, f"{pnum:0{pad_width}d}.jpg")
                    with open(fp, "wb") as f:
                        f.write(b"ok")
                    return fp, 2, f"https://cdn.example/{gid}/{pnum}.jpg"

                sp._fetch_html = _fake_fetch
                sp._download_single_page = _fake_dl
                return sp

            eh_spider.set_event_emitter(_capture)
            try:
                # 第一轮：第 2 页失败 -> 不应标记完成
                asyncio.run(_make_spider()._run())
                self.assertEqual(len(emitted), 1)
                self.assertFalse(emitted[0]["extra_metadata"]["download_completed"])
                db = MediaDatabase(db_path)
                try:
                    db.upsert_crawled_works_batch(emitted)
                finally:
                    db.close_all()
                self.assertEqual(load_completed_gallery_ids(db_path), set())

                # 第二轮：第 2 页恢复成功 -> 标记完成
                fail_page2 = False
                emitted.clear()
                sp2 = _make_spider()
                asyncio.run(sp2._run())
                self.assertEqual(sp2.stats["skipped"], 1)  # 第 1 页本地已存在
                self.assertEqual(sp2.stats["downloaded"], 1)  # 仅补下第 2 页
                self.assertTrue(emitted[-1]["extra_metadata"]["download_completed"])
            finally:
                eh_spider.set_event_emitter(None)

    def test_exact_20_page_boundary_marks_completed(self):
        from plugins.ehentai import spider as eh_spider

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "eh_lib")
            db_path = os.path.join(tmp, "ehentai.db")
            os.makedirs(lib_dir, exist_ok=True)
            cfg = {
                "paths": {"library_path": lib_dir},
                "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=abc"},
                "crawler": {"favcats": [0], "use_exhentai": False, "max_nl_retries": 0},
            }
            emitted: list[dict] = []

            sp = eh_spider.EHentaiFavoritesSpider(cfg=cfg, db_path=db_path, downloader=None, mode="update")

            async def _fake_fetch(url: str) -> str:
                if "favorites.php" in url:
                    return _make_favorites_html([("30001", "eeee5555", "Twenty Pages")])
                return _make_gallery_html("30001", "Twenty Pages", 20)

            async def _fake_dl(gid: str, pnum: int, pad_width: int, viewer_url: str, abs_gal_dir: str):
                fp = os.path.join(abs_gal_dir, f"{pnum:0{pad_width}d}.jpg")
                with open(fp, "wb") as f:
                    f.write(b"x")
                return fp, 1, f"https://cdn.example/{gid}/{pnum}.jpg"

            sp._fetch_html = _fake_fetch
            sp._download_single_page = _fake_dl
            eh_spider.set_event_emitter(
                lambda ev, payload: emitted.extend(payload.get("items") or []) if ev == "works_batch" else None
            )
            try:
                asyncio.run(sp._run())
            finally:
                eh_spider.set_event_emitter(None)

            self.assertEqual(len(emitted), 1)
            self.assertEqual(len(emitted[0]["media_files"]), 20)
            self.assertTrue(emitted[0]["extra_metadata"]["download_completed"])

    def test_traverse_mode_still_validates_completed_gallery(self):
        from core.db import MediaDatabase
        from plugins.ehentai import spider as eh_spider

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "eh_lib")
            db_path = os.path.join(tmp, "ehentai.db")
            gal_dir = os.path.join(lib_dir, "0_FavZero", "Done Traverse(40001)")
            os.makedirs(gal_dir, exist_ok=True)
            with open(os.path.join(gal_dir, "001.jpg"), "wb") as f:
                f.write(b"img1")

            db = MediaDatabase(db_path)
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "ehentai",
                            "work_id": "40001",
                            "creator_handle": "favcat_0",
                            "creator_display_name": "FavZero",
                            "creator_favcat": 0,
                            "creator_favcat_name": "FavZero",
                            "library_root": lib_dir,
                            "folder_rel_path": "0_FavZero",
                            "title": "Done Traverse",
                            "extra_metadata": {"gid": "40001", "total_pages": 1, "download_completed": True},
                            "media_files": [
                                {"media_index": 0, "rel_path": "0_FavZero/Done Traverse(40001)/001.jpg", "file_size": 4}
                            ],
                        }
                    ]
                )
            finally:
                db.close_all()

            fetched_urls: list[str] = []
            emitted: list[dict] = []
            cfg = {
                "paths": {"library_path": lib_dir},
                "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=abc"},
                "crawler": {"favcats": [0], "use_exhentai": False, "max_nl_retries": 0},
            }
            sp = eh_spider.EHentaiFavoritesSpider(cfg=cfg, db_path=db_path, downloader=None, mode="traverse")

            async def _fake_fetch(url: str) -> str:
                fetched_urls.append(url)
                if "favorites.php" in url:
                    return _make_favorites_html([("40001", "ffff6666", "Done Traverse")])
                return _make_gallery_html("40001", "Done Traverse", 1)

            sp._fetch_html = _fake_fetch
            eh_spider.set_event_emitter(
                lambda ev, payload: emitted.extend(payload.get("items") or []) if ev == "works_batch" else None
            )
            try:
                asyncio.run(sp._run())
            finally:
                eh_spider.set_event_emitter(None)

            self.assertTrue(any("/g/40001/" in u for u in fetched_urls))
            self.assertEqual(sp.stats["downloaded"], 0)
            self.assertEqual(sp.stats["skipped"], 1)
            self.assertTrue(emitted[-1]["extra_metadata"]["download_completed"])

    def test_scanner_resets_completed_when_disk_pages_deleted(self):
        from core.db import MediaDatabase
        from plugins.ehentai.gallery_downloader import load_completed_gallery_ids

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "eh_lib")
            db_path = os.path.join(tmp, "ehentai.db")
            gal_dir = os.path.join(lib_dir, "0_FavZero", "Sample(50001)")
            os.makedirs(gal_dir, exist_ok=True)
            for p in (1, 2, 3):
                with open(os.path.join(gal_dir, f"{p:03d}.jpg"), "wb") as f:
                    f.write(b"page-data")

            db = MediaDatabase(db_path)
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "ehentai",
                            "work_id": "50001",
                            "creator_handle": "favcat_0",
                            "creator_display_name": "FavZero",
                            "creator_favcat": 0,
                            "creator_favcat_name": "FavZero",
                            "library_root": lib_dir,
                            "folder_rel_path": "0_FavZero",
                            "title": "Sample",
                            "extra_metadata": {"gid": "50001", "total_pages": 3, "download_completed": True},
                            "media_files": [
                                {"media_index": i, "rel_path": f"0_FavZero/Sample(50001)/{i + 1:03d}.jpg", "file_size": 9}
                                for i in range(3)
                            ],
                        }
                    ]
                )
                self.assertEqual(load_completed_gallery_ids(db_path), {"50001"})

                # 手工删掉第 3 页后执行目录对账 -> 自动重置为未完成
                os.remove(os.path.join(gal_dir, "003.jpg"))
                db.scan_two_level_gallery_folder("ehentai", lib_dir, probe_dimensions=False)
            finally:
                db.close_all()

            self.assertEqual(load_completed_gallery_ids(db_path), set())

    def test_migration_019_backfill_and_idempotent(self):
        from core.db import MediaDatabase

        mig = _load_migration_019()

        with tempfile.TemporaryDirectory() as tmp:
            db_dir = os.path.join(tmp, "plugins", "ehentai", "data")
            lib_dir = os.path.join(tmp, "eh_lib")
            os.makedirs(db_dir, exist_ok=True)
            os.makedirs(lib_dir, exist_ok=True)
            db_path = os.path.join(db_dir, "ehentai.db")

            db = MediaDatabase(db_path)
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "ehentai",
                            "work_id": "60001",
                            "creator_handle": "favcat_0",
                            "creator_display_name": "FavZero",
                            "creator_favcat": 0,
                            "creator_favcat_name": "FavZero",
                            "library_root": lib_dir,
                            "folder_rel_path": "0_FavZero",
                            "title": "Old Complete",
                            "extra_metadata": {"gid": "60001", "total_pages": 2},
                            "media_files": [
                                {"media_index": 0, "rel_path": "0_FavZero/Old Complete(60001)/001.jpg", "file_size": 10},
                                {"media_index": 1, "rel_path": "0_FavZero/Old Complete(60001)/002.jpg", "file_size": 10},
                            ],
                        },
                        {
                            "source": "ehentai",
                            "work_id": "60002",
                            "creator_handle": "favcat_0",
                            "creator_display_name": "FavZero",
                            "creator_favcat": 0,
                            "creator_favcat_name": "FavZero",
                            "library_root": lib_dir,
                            "folder_rel_path": "0_FavZero",
                            "title": "Old Incomplete",
                            "extra_metadata": {"gid": "60002", "total_pages": 5},
                            "media_files": [
                                {"media_index": 0, "rel_path": "0_FavZero/Old Incomplete(60002)/001.jpg", "file_size": 10},
                                {"media_index": 1, "rel_path": "0_FavZero/Old Incomplete(60002)/002.jpg", "file_size": 10},
                            ],
                        },
                        {
                            "source": "ehentai",
                            "work_id": "60003",
                            "creator_handle": "favcat_0",
                            "creator_display_name": "FavZero",
                            "creator_favcat": 0,
                            "creator_favcat_name": "FavZero",
                            "library_root": lib_dir,
                            "folder_rel_path": "0_FavZero",
                            "title": "Already Tagged",
                            "extra_metadata": {"gid": "60003", "total_pages": 1, "download_completed": False},
                            "media_files": [
                                {"media_index": 0, "rel_path": "0_FavZero/Already Tagged(60003)/001.jpg", "file_size": 10},
                            ],
                        },
                    ]
                )
            finally:
                db.close_all()

            res1 = mig.migrate(tmp)
            self.assertFalse(res1["skipped"])
            self.assertEqual(res1["updated"], 2)
            self.assertEqual(res1["completed"], 1)
            self.assertEqual(res1["incomplete"], 1)
            self.assertTrue(res1["backup_dir"] and os.path.isdir(res1["backup_dir"]))

            conn = sqlite3.connect(db_path)
            try:
                rows = dict(
                    conn.execute("SELECT work_id, extra_metadata_json FROM works WHERE source = 'ehentai'").fetchall()
                )
            finally:
                conn.close()

            self.assertIs(json.loads(rows["60001"])["download_completed"], True)
            self.assertIs(json.loads(rows["60002"])["download_completed"], False)
            self.assertIs(json.loads(rows["60003"])["download_completed"], False)

            res2 = mig.migrate(tmp)
            self.assertTrue(res2["skipped"])
            self.assertEqual(res2["updated"], 0)
            self.assertIsNone(res2["backup_dir"])

    def test_engine_init_completes_immediately_and_schedules_task(self):
        from core.creeper import Engine
        from plugins.ehentai import spider as eh_spider

        async def _verify():
            with tempfile.TemporaryDirectory() as tmp:
                lib_dir = os.path.join(tmp, "eh_lib")
                db_path = os.path.join(tmp, "ehentai.db")
                cfg = {
                    "paths": {"library_path": lib_dir},
                    "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=abc"},
                    "crawler": {"favcats": [0], "use_exhentai": False, "max_nl_retries": 0},
                }
                sp = eh_spider.EHentaiFavoritesSpider(cfg=cfg, db_path=db_path, downloader=None, mode="update")
                gate = asyncio.Event()
                started = asyncio.Event()

                async def _blocked_run():
                    started.set()
                    await gate.wait()

                sp._run = _blocked_run
                engine = Engine()
                try:
                    await asyncio.wait_for(engine.crawl(sp), timeout=1.0)
                    self.assertIsNotNone(sp.task)
                    self.assertFalse(sp.task.done())
                    await asyncio.wait_for(started.wait(), timeout=1.0)
                    gate.set()
                    await asyncio.wait_for(sp.task, timeout=1.0)
                finally:
                    await engine.aclose()

        asyncio.run(_verify())

    def test_parse_favcat_counts_and_skip_empty_favcats(self):
        from plugins.ehentai import parser as eh_parser
        from plugins.ehentai import spider as eh_spider

        def _make_full_fp_html(counts: dict[int, int], galleries: list[tuple[str, str, str]], next_url: str = "") -> str:
            fps = "\n".join(
                f'<div class="fp" onclick="document.location=\'https://e-hentai.org/favorites.php?favcat={cat}\'">'
                f'<div style="float:right">{cnt}</div><div class="i"></div><div style="float:left">Fav {cat}</div></div>'
                for cat, cnt in counts.items()
            )
            links = "\n".join(
                f'<a href="https://e-hentai.org/g/{gid}/{tok}/"><div class="glink">{title}</div></a>'
                for gid, tok, title in galleries
            )
            nxt = f'<a id="dnext" href="{next_url}">Next</a>' if next_url else ""
            return f"<html><body>{fps}{links}{nxt}</body></html>"

        html = _make_full_fp_html(
            {0: 1, 1: 0, 2: 0, 3: 0},
            [("80001", "aaaa1111", "Only One")],
        )
        parsed = eh_parser.parse_favorites_page(html, "https://e-hentai.org")
        self.assertEqual(parsed["favcat_counts"], {0: 1, 1: 0, 2: 0, 3: 0})
        self.assertEqual(parsed["favcat_names"][0], "Fav 0")

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "eh_lib")
            db_path = os.path.join(tmp, "ehentai.db")
            cfg = {
                "paths": {"library_path": lib_dir},
                "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=abc"},
                "crawler": {"favcats": [0, 1, 2, 3], "use_exhentai": False, "max_nl_retries": 0},
            }
            fetched_urls: list[str] = []
            sp = eh_spider.EHentaiFavoritesSpider(cfg=cfg, db_path=db_path, downloader=None, mode="update")

            async def _fake_fetch(url: str) -> str:
                fetched_urls.append(url)
                if "favorites.php?favcat=0" in url:
                    return html
                if "/g/80001/" in url:
                    return _make_gallery_html("80001", "Only One", 1)
                raise AssertionError(f"Should not fetch empty favcat: {url}")

            async def _fake_dl(gid: str, pnum: int, pad_width: int, viewer_url: str, abs_gal_dir: str):
                fp = os.path.join(abs_gal_dir, f"{pnum:0{pad_width}d}.jpg")
                with open(fp, "wb") as f:
                    f.write(b"ok")
                return fp, 2, f"https://cdn.example/{gid}/{pnum}.jpg"

            sp._fetch_html = _fake_fetch
            sp._download_single_page = _fake_dl
            asyncio.run(sp._run())

            fav_fetches = [u for u in fetched_urls if "favorites.php" in u]
            self.assertEqual(fav_fetches, ["https://e-hentai.org/favorites.php?favcat=0"])
            self.assertEqual(sp.total_galleries, 1)
            self.assertEqual(sp.completed_galleries, 1)

    def test_update_mode_early_stops_and_safety_valve_prevents_miss(self):
        from core.db import MediaDatabase
        from plugins.ehentai import spider as eh_spider

        def _make_fp_page(remote_total: int, galleries: list[tuple[str, str, str]], next_url: str = "") -> str:
            fp = (
                '<div class="fp" onclick="document.location=\'https://e-hentai.org/favorites.php?favcat=0\'">'
                f'<div style="float:right">{remote_total}</div><div class="i"></div><div style="float:left">FavZero</div></div>'
            )
            links = "\n".join(
                f'<a href="https://e-hentai.org/g/{gid}/{tok}/"><div class="glink">{title}</div></a>'
                for gid, tok, title in galleries
            )
            nxt = f'<a id="dnext" href="{next_url}">Next</a>' if next_url else ""
            return f"<html><body>{fp}{links}{nxt}</body></html>"

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "eh_lib")
            db_path = os.path.join(tmp, "ehentai.db")
            os.makedirs(lib_dir, exist_ok=True)
            db = MediaDatabase(db_path)
            try:
                db.upsert_crawled_works_batch(
                    [
                        {
                            "source": "ehentai",
                            "work_id": "70001",
                            "creator_handle": "favcat_0",
                            "creator_display_name": "FavZero",
                            "creator_favcat": 0,
                            "creator_favcat_name": "FavZero",
                            "library_root": lib_dir,
                            "folder_rel_path": "0_FavZero",
                            "title": "Done 1",
                            "extra_metadata": {"gid": "70001", "total_pages": 1, "download_completed": True},
                            "media_files": [{"media_index": 0, "rel_path": "0_FavZero/Done 1(70001)/001.jpg", "file_size": 10}],
                        },
                        {
                            "source": "ehentai",
                            "work_id": "70002",
                            "creator_handle": "favcat_0",
                            "creator_display_name": "FavZero",
                            "creator_favcat": 0,
                            "creator_favcat_name": "FavZero",
                            "library_root": lib_dir,
                            "folder_rel_path": "0_FavZero",
                            "title": "Done 2",
                            "extra_metadata": {"gid": "70002", "total_pages": 1, "download_completed": True},
                            "media_files": [{"media_index": 0, "rel_path": "0_FavZero/Done 2(70002)/001.jpg", "file_size": 10}],
                        },
                    ]
                )
            finally:
                db.close_all()

            cfg = {
                "paths": {"library_path": lib_dir},
                "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=abc"},
                "crawler": {"favcats": [0], "use_exhentai": False, "max_nl_retries": 0},
            }

            # 子用例 A：远程总数=2 与本地完全一致，第 1 页全已完成 -> 提前结束，不拉第 2 页
            fetched_a: list[str] = []
            sp_a = eh_spider.EHentaiFavoritesSpider(cfg=cfg, db_path=db_path, downloader=None, mode="update")

            async def _fetch_a(url: str) -> str:
                fetched_a.append(url)
                if "next=70001" in url:
                    return _make_fp_page(2, [("70002", "bbbb2222", "Done 2")])
                return _make_fp_page(
                    2,
                    [("70001", "aaaa1111", "Done 1")],
                    next_url="https://e-hentai.org/favorites.php?favcat=0&next=70001",
                )

            sp_a._fetch_html = _fetch_a
            asyncio.run(sp_a._run())
            self.assertEqual(fetched_a, ["https://e-hentai.org/favorites.php?favcat=0"])

            # 子用例 B：远程总数=3 > 本地总数=2（第 2 页有新图集 70003）-> 安全阀阻止误停，继续翻页抓 70003
            fetched_b: list[str] = []
            sp_b = eh_spider.EHentaiFavoritesSpider(cfg=cfg, db_path=db_path, downloader=None, mode="update")

            async def _fetch_b(url: str) -> str:
                fetched_b.append(url)
                if "next=70001" in url:
                    return _make_fp_page(3, [("70003", "cccc3333", "Missed Old Add")])
                if "favorites.php" in url:
                    return _make_fp_page(
                        3,
                        [("70001", "aaaa1111", "Done 1")],
                        next_url="https://e-hentai.org/favorites.php?favcat=0&next=70001",
                    )
                return _make_gallery_html("70003", "Missed Old Add", 1)

            async def _dl_b(gid: str, pnum: int, pad_width: int, viewer_url: str, abs_gal_dir: str):
                fp = os.path.join(abs_gal_dir, f"{pnum:0{pad_width}d}.jpg")
                with open(fp, "wb") as f:
                    f.write(b"ok")
                return fp, 2, f"https://cdn.example/{gid}/{pnum}.jpg"

            sp_b._fetch_html = _fetch_b
            sp_b._download_single_page = _dl_b
            asyncio.run(sp_b._run())
            self.assertTrue(any("next=70001" in u for u in fetched_b))
            self.assertTrue(any("/g/70003/" in u for u in fetched_b))

            # 子用例 C：traverse 模式下非空夹完整翻页（不早停），同时仍零请求跳过空夹
            cfg_t = {
                "paths": {"library_path": lib_dir},
                "auth": {"cookies": "ipb_member_id=1; ipb_pass_hash=abc"},
                "crawler": {"favcats": [0, 1], "use_exhentai": False, "max_nl_retries": 0},
            }
            fetched_t: list[str] = []
            sp_t = eh_spider.EHentaiFavoritesSpider(cfg=cfg_t, db_path=db_path, downloader=None, mode="traverse")

            async def _fetch_t(url: str) -> str:
                fetched_t.append(url)
                fp_both = (
                    '<div class="fp" onclick="document.location=\'https://e-hentai.org/favorites.php?favcat=0\'">'
                    '<div style="float:right">2</div><div class="i"></div><div style="float:left">FavZero</div></div>'
                    '<div class="fp" onclick="document.location=\'https://e-hentai.org/favorites.php?favcat=1\'">'
                    '<div style="float:right">0</div><div class="i"></div><div style="float:left">EmptyOne</div></div>'
                )
                if "favcat=1" in url:
                    raise AssertionError("Should skip empty favcat 1 in traverse mode")
                if "next=70001" in url:
                    return f'<html><body>{fp_both}<a href="https://e-hentai.org/g/70002/bbbb2222/"><div class="glink">Done 2</div></a></body></html>'
                if "favorites.php" in url:
                    return (
                        f'<html><body>{fp_both}<a href="https://e-hentai.org/g/70001/aaaa1111/"><div class="glink">Done 1</div></a>'
                        '<a id="dnext" href="https://e-hentai.org/favorites.php?favcat=0&next=70001">Next</a></body></html>'
                    )
                gid = "70001" if "/70001/" in url else "70002"
                return _make_gallery_html(gid, f"Done {gid}", 1)

            sp_t._fetch_html = _fetch_t
            sp_t._download_single_page = _dl_b
            asyncio.run(sp_t._run())
            self.assertTrue(any("next=70001" in u for u in fetched_t))
            self.assertFalse(any("favcat=1" in u for u in fetched_t))


if __name__ == "__main__":
    unittest.main()
