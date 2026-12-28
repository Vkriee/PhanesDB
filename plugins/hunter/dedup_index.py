"""
哈基米跨库与本地目录已入库作品去重索引 (plugins/hunter/dedup_index.py)。
"""

from __future__ import annotations

import os
import sqlite3
import time


class LibraryDedupIndex:
    """
    跨库与本地目录的已入库作品去重索引。

    覆盖来源：
    1. plugins/hunter/data/hunter.db（已入库捕猎作品，即使原会话被删仍保留去重记录）
    2. plugins/pixiv/data/pixiv.db（Pixiv 插件已抓取入库的作品）
    3. 本地捕猎媒体库目录 <library_root>/hunter_<site>/ 下的已落盘文件
    """

    def __init__(
        self,
        *,
        hunter_db_path: str,
        pixiv_db_path: str | None = None,
        library_root: str | None = None,
        refresh_interval_sec: float = 5.0,
    ) -> None:
        self.hunter_db_path = hunter_db_path
        self.pixiv_db_path = pixiv_db_path
        self.library_root = library_root
        self.refresh_interval_sec = max(0.0, float(refresh_interval_sec))

        self._hunter_work_ids: set[str] = set()
        self._hunter_urls: set[str] = set()
        self._pixiv_work_ids: set[str] = set()
        self._disk_keys: set[tuple[str, str]] = set()

        self._hunter_mtime: float = -1.0
        self._pixiv_mtime: float = -1.0
        self._last_check_ts: float = 0.0
        self._disk_loaded: bool = False
        self.refresh(force=True)

    @staticmethod
    def _norm_url(url: str) -> str:
        return str(url or "").strip().rstrip("/").lower()

    @staticmethod
    def _read_db_works(db_path: str, *, include_urls: bool) -> tuple[set[str], set[str]]:
        wids: set[str] = set()
        urls: set[str] = set()
        if not db_path or not os.path.isfile(db_path):
            return wids, urls
        conn: sqlite3.Connection | None = None
        try:
            try:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            except Exception:
                conn = sqlite3.connect(db_path, timeout=2.0)
            if include_urls:
                rows = conn.execute("SELECT work_id, source_url FROM works").fetchall()
                for r in rows:
                    wid = str(r[0] or "").strip().lower()
                    if wid:
                        wids.add(wid)
                    u = LibraryDedupIndex._norm_url(str(r[1] or ""))
                    if u:
                        urls.add(u)
            else:
                rows = conn.execute("SELECT work_id FROM works").fetchall()
                for r in rows:
                    wid = str(r[0] or "").strip().lower()
                    if wid:
                        wids.add(wid)
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        return wids, urls

    def _scan_library_disk(self) -> set[tuple[str, str]]:
        keys: set[tuple[str, str]] = set()
        root = self.library_root
        if not root or not os.path.isdir(root):
            return keys
        try:
            for entry in os.scandir(root):
                if not entry.is_dir():
                    continue
                dname = entry.name.lower()
                if not dname.startswith("hunter_"):
                    continue
                site = dname[len("hunter_") :].strip()
                if not site:
                    continue
                try:
                    for f in os.scandir(entry.path):
                        if not f.is_file():
                            continue
                        stem = os.path.splitext(f.name)[0].strip().lower()
                        if not stem:
                            continue
                        keys.add((site, stem))
                        prefix = f"{site}_"
                        if stem.startswith(prefix) and len(stem) > len(prefix):
                            keys.add((site, stem[len(prefix) :]))
                except OSError:
                    continue
        except OSError:
            pass
        return keys

    def refresh(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and self.refresh_interval_sec > 0 and (now - self._last_check_ts) < self.refresh_interval_sec:
            return
        self._last_check_ts = now

        if self.hunter_db_path and os.path.isfile(self.hunter_db_path):
            try:
                mt = float(os.path.getmtime(self.hunter_db_path))
            except OSError:
                mt = -1.0
            if force or mt != self._hunter_mtime:
                wids, urls = self._read_db_works(self.hunter_db_path, include_urls=True)
                self._hunter_work_ids = wids
                self._hunter_urls = urls
                self._hunter_mtime = mt
        elif force:
            self._hunter_work_ids = set()
            self._hunter_urls = set()
            self._hunter_mtime = -1.0

        if self.pixiv_db_path and os.path.isfile(self.pixiv_db_path):
            try:
                mt = float(os.path.getmtime(self.pixiv_db_path))
            except OSError:
                mt = -1.0
            if force or mt != self._pixiv_mtime:
                wids, _ = self._read_db_works(self.pixiv_db_path, include_urls=False)
                self._pixiv_work_ids = wids
                self._pixiv_mtime = mt
        elif force:
            self._pixiv_work_ids = set()
            self._pixiv_mtime = -1.0

        if force or not self._disk_loaded:
            self._disk_keys = self._scan_library_disk()
            self._disk_loaded = True

    def is_imported(self, source_site: str, source_work_id: str, source_url: str = "") -> bool:
        self.refresh(force=False)
        site_l = str(source_site or "").strip().lower()
        wid_l = str(source_work_id or "").strip().lower()
        if not wid_l:
            return False
        if f"{site_l}_{wid_l}" in self._hunter_work_ids or wid_l in self._hunter_work_ids:
            return True
        url_norm = self._norm_url(source_url)
        if url_norm and url_norm in self._hunter_urls:
            return True
        if site_l == "pixiv" and wid_l in self._pixiv_work_ids:
            return True
        if (site_l, wid_l) in self._disk_keys:
            return True
        return False
