"""
EHentai 异步爬虫实现 (plugins/ehentai/spider.py)。

特性：
1. 三级 HTML 解析链路：收藏夹列表 (favcat 0..9) -> 图集主页 (元数据/标签/页码) -> 单图查看页 (img#img + ?nl 换节点重试)。
2. 收藏夹变更自动移动本地文件夹：`{library_path}/{favcat}_{收藏夹名}/{图集文件夹}`，
   输出 `[MOVE]` 日志并同步更新数据库内相对路径，100% 保留标签与收藏状态，不重下已存在图片。
3. 自动识别 `509.gif` 配额耗尽与临时封禁提示，命中立即停止本轮并告警。
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from typing import Any, Callable

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.abspath(os.path.join(_PLUGIN_DIR, "..", ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from core.creeper import BaseSpider, logger
from core.plugin_sdk import get_spider_blacklisted_ids, resolve_plugin_library_path
from plugins.ehentai.archiver import (
    ArchiveDownloadResult,
    download_gallery_archive,
    normalize_image_quality,
)
from plugins.ehentai.favcat_sync import (
    build_gallery_work_record,
    favcat_creator_handle,
    format_favcat_dir,
    format_gallery_dir,
    reconcile_favcat_folder_moves as _reconcile_favcat_folder_moves,
    resolve_gallery_url_from_db,
)
from plugins.ehentai.gallery_downloader import (
    crawl_gallery,
    download_single_page,
    load_local_gallery_states,
)
from plugins.ehentai.parser import (
    EHAuthError,
    EHBanError,
    EHQuotaExhaustedError,
    check_eh_page_health,
    classify_gallery_group,
    parse_favorites_page,
    parse_gallery_page,
    parse_image_viewer_page,
)

__all__ = [
    "EHentaiFavoritesSpider",
    "EHGalleryNotFoundError",
    "favcat_creator_handle",
    "format_favcat_dir",
    "format_gallery_dir",
    "reconcile_favcat_folder_moves",
    "set_event_emitter",
]


class EHGalleryNotFoundError(RuntimeError):
    """图集不存在、已被删除或仅限里站访问 (HTTP 404/410)。"""


_EVENT_EMITTER: Callable[[str, dict[str, Any]], None] | None = None


def set_event_emitter(fn: Callable[[str, dict[str, Any]], None] | None) -> None:
    global _EVENT_EMITTER
    _EVENT_EMITTER = fn


def _emit(event_type: str, payload: dict[str, Any]) -> None:
    if _EVENT_EMITTER is not None:
        try:
            _EVENT_EMITTER(event_type, payload)
        except Exception:
            pass


def reconcile_favcat_folder_moves(
    db_path: str,
    library_path: str,
    fav_map: dict[str, tuple[int, str, str]],
    emit_fn: Callable[[str, dict[str, Any]], None] = _emit,
    *,
    base_url: str = "https://e-hentai.org",
) -> int:
    return _reconcile_favcat_folder_moves(db_path, library_path, fav_map, emit_fn, base_url=base_url)


class EHentaiFavoritesSpider(BaseSpider):
    def __init__(
        self,
        *,
        cfg: dict[str, Any],
        db_path: str,
        downloader,
        mode: str = "update",
        single_creator: str | None = None,
        max_pages: int | None = None,
    ):
        super().__init__()
        self.cfg = cfg
        self.db_path = db_path
        self.downloader = downloader
        self.mode = mode
        self.single_creator = (single_creator or "").strip()
        self.max_pages = max_pages
        self.name = "EHentai:Favorites"

        crawler = cfg.get("crawler") or {}
        self.use_exhentai = bool(crawler.get("use_exhentai", False))
        self.use_gp_archive = bool(crawler.get("use_gp_archive", False))
        self.image_quality = normalize_image_quality(crawler.get("image_quality", "orig"))
        self.allow_quality_downgrade = bool(crawler.get("allow_quality_downgrade", True))
        self.base_url = "https://exhentai.org" if self.use_exhentai else "https://e-hentai.org"
        self.favcats: list[int] = [int(x) for x in (crawler.get("favcats") or list(range(10)))]
        self._single_favcat: int | None = None
        self._is_single_gallery: bool = False
        if self.single_creator:
            m_fav = re.fullmatch(r"favcat_([0-9])", self.single_creator, re.I)
            if m_fav:
                self._single_favcat = int(m_fav.group(1))
                self.favcats = [self._single_favcat]
            else:
                self._is_single_gallery = True
        self.max_nl_retries = max(0, int(crawler.get("max_nl_retries", 3)))
        self.library_path = resolve_plugin_library_path(_PLUGIN_DIR, cfg)
        self.cookies_str = str(cfg.get("auth", {}).get("cookies") or "").strip()

        self.current_page_num = 0
        self.total_galleries = 0
        self.completed_galleries = 0
        self.active_target = ""
        self._start_time = 0.0
        self._completed_gids: set[str] = set()
        self.stats: dict[str, Any] = {
            "tweets": 0,
            "tags": 0,
            "downloaded": 0,
            "copied": 0,
            "skipped": 0,
            "failed": 0,
            "bytes": 0,
            "stubbed_images": 0,
        }

    def _eh_headers(self) -> dict[str, str]:
        return {
            "Referer": self.base_url + "/",
            "Cookie": self.cookies_str,
        }

    async def _fetch_html(self, url: str) -> str:
        req = self.downloader.build_request("GET", url, headers=self._eh_headers())
        resp = await self.downloader.send(req)
        ctype = resp.headers.get("content-type", "")
        text = resp.text
        if resp.status_code != 200:
            check_eh_page_health(text, status_code=resp.status_code, content_type=ctype)
            if resp.status_code in (404, 410):
                raise EHGalleryNotFoundError(f"图集不存在、已被删除或仅限里站 (HTTP {resp.status_code}): {url}")
            raise RuntimeError(f"请求失败 HTTP {resp.status_code}: {url}")
        return text

    async def init(self):
        return self._run()

    async def _process_entries(self, entries: list[dict[str, Any]]) -> None:
        for entry in entries:
            gid = str(entry.get("gid") or "").strip()
            if self.mode == "update" and not self._is_single_gallery and gid and gid in self._completed_gids:
                self.stats["skipped"] += 1
                self.completed_galleries += 1
                logger.info("EHentai", "skip", f"图集 {gid} 已下载完成，跳过校验")
                continue
            try:
                await self._crawl_gallery(entry)
            except (EHQuotaExhaustedError, EHBanError, EHAuthError, asyncio.CancelledError):
                raise
            except EHGalleryNotFoundError as nf_ex:
                self.stats["failed"] += 1
                logger.warning("EHentai", "skip", f"跳过不可访问图集 {entry.get('gid')}: {nf_ex}")
            except Exception as gal_ex:
                self.stats["failed"] += 1
                logger.warning("EHentai", "skip", f"图集 {entry.get('gid')} 抓取异常已跳过: {gal_ex}")
            finally:
                self.completed_galleries += 1

    async def _scan_single_favcat(
        self,
        cat: int,
        *,
        seen_gids: set[str],
        known_favcat_counts: dict[int, int],
        local_states: dict[str, dict[str, Any]],
        local_cat_counts: dict[int, int],
        blacklisted_ids: set[str],
    ) -> tuple[list[dict[str, Any]], dict[str, tuple[int, str, str]]]:
        cat_entries: list[dict[str, Any]] = []
        cat_fav_map: dict[str, tuple[int, str, str]] = {}
        page_url: str | None = f"{self.base_url}/favorites.php?favcat={cat}"
        cat_page = 0
        cat_new_found = 0
        consecutive_synced_pages = 0

        try:
            while page_url:
                cat_page += 1
                self.active_target = f"收藏夹 {cat}"
                self.current_page_num = cat_page
                html_txt = await self._fetch_html(page_url)
                parsed = parse_favorites_page(html_txt, self.base_url)

                counts = parsed.get("favcat_counts") or {}
                if counts:
                    known_favcat_counts.update(counts)
                cat_name = parsed["favcat_names"].get(cat, f"Favorites {cat}")

                page_added = 0
                page_new = 0
                page_incomplete = 0
                page_moved = 0
                for g in parsed["galleries"]:
                    gid = str(g["gid"]).strip()
                    if not gid or gid in seen_gids:
                        continue
                    seen_gids.add(gid)
                    cat_fav_map[gid] = (cat, cat_name, g["url"])
                    cat_entries.append({**g, "favcat": cat, "favcat_name": cat_name})
                    self.total_galleries += 1
                    page_added += 1

                    if gid in blacklisted_ids:
                        continue
                    st = local_states.get(gid)
                    if st is None:
                        page_new += 1
                        cat_new_found += 1
                    else:
                        old_cat = st.get("favcat")
                        old_name = str(st.get("favcat_name") or "").strip()
                        if old_cat != cat or (old_name and old_name != cat_name):
                            page_moved += 1
                            if old_cat != cat:
                                cat_new_found += 1
                        if not st.get("completed"):
                            page_incomplete += 1

                logger.info(
                    "EHentai",
                    "scan",
                    f"收藏夹 {cat} ({cat_name}) 第 {cat_page} 页: {page_added} 本 "
                    f"(新增 {page_new} / 待补 {page_incomplete} / 迁移 {page_moved})",
                )

                next_url = parsed["next_url"]
                if not next_url or next_url == page_url:
                    break
                if self.max_pages and cat_page >= self.max_pages:
                    break

                if self.mode == "update":
                    if page_new > 0 or page_incomplete > 0 or page_moved > 0:
                        consecutive_synced_pages = 0
                    else:
                        consecutive_synced_pages += 1

                    remote_cnt = known_favcat_counts.get(cat)
                    local_cnt = local_cat_counts.get(cat, 0)
                    stop_threshold: int | None
                    if remote_cnt is not None:
                        if local_cnt + cat_new_found >= remote_cnt:
                            stop_threshold = 1
                        elif local_cnt + cat_new_found + len(blacklisted_ids) >= remote_cnt:
                            stop_threshold = 2
                        else:
                            stop_threshold = None
                    else:
                        stop_threshold = 2

                    if stop_threshold is not None and consecutive_synced_pages >= stop_threshold:
                        logger.info(
                            "EHentai",
                            "scan",
                            f"收藏夹 {cat} ({cat_name}) 连续 {consecutive_synced_pages} 页已同步，增量提前结束翻页",
                        )
                        break

                page_url = next_url
        except (EHQuotaExhaustedError, EHBanError, EHAuthError, asyncio.CancelledError):
            raise
        except Exception as cat_ex:
            logger.warning("EHentai", "skip", f"扫描收藏夹 {cat} 第 {cat_page} 页异常，已跳过: {cat_ex}")

        return cat_entries, cat_fav_map

    async def _run(self) -> None:
        self._start_time = time.monotonic()
        os.makedirs(self.library_path, exist_ok=True)

        try:
            if self._is_single_gallery:
                self._completed_gids = set()
                target_url = await self._resolve_single_gallery_url(self.single_creator)
                if not target_url:
                    logger.info("EHentai", "empty", f"未找到指定图集: {self.single_creator}")
                    return
                gid_m = re.search(r"/g/(\d+)/([0-9a-fA-F]+)", target_url)
                if not gid_m:
                    logger.info("EHentai", "empty", f"无法解析图集链接: {target_url}")
                    return
                entry = {
                    "gid": gid_m.group(1),
                    "token": gid_m.group(2),
                    "url": target_url,
                    "favcat": 0,
                    "favcat_name": "Favorites 0",
                }
                self.total_galleries = 1
                await self._process_entries([entry])
                return

            if self._single_favcat is not None:
                logger.info("EHentai", "scan", f"单收藏夹模式：仅同步收藏夹 {self._single_favcat}")

            # 前置一次轻量查询加载本地完成态、收藏夹归属与黑名单，支持按夹流式扫描与增量早停
            local_states, local_cat_counts = await asyncio.to_thread(load_local_gallery_states, self.db_path)
            if self.mode == "update":
                self._completed_gids = {gid for gid, st in local_states.items() if st.get("completed")}
            else:
                self._completed_gids = set()
            blacklisted_ids = await asyncio.to_thread(
                get_spider_blacklisted_ids, self, db_path=self.db_path, source="ehentai"
            )

            seen_gids: set[str] = set()
            known_favcat_counts: dict[int, int] = {}
            skipped_empty_cats: list[int] = []

            for cat in self.favcats:
                if known_favcat_counts.get(cat) == 0:
                    skipped_empty_cats.append(cat)
                    continue

                cat_entries, cat_fav_map = await self._scan_single_favcat(
                    cat,
                    seen_gids=seen_gids,
                    known_favcat_counts=known_favcat_counts,
                    local_states=local_states,
                    local_cat_counts=local_cat_counts,
                    blacklisted_ids=blacklisted_ids,
                )

                if cat_fav_map:
                    moved = await asyncio.to_thread(
                        reconcile_favcat_folder_moves,
                        self.db_path,
                        self.library_path,
                        cat_fav_map,
                        _emit,
                        base_url=self.base_url,
                    )
                    if moved > 0:
                        logger.info("EHentai", "move", f"收藏夹 {cat} 完成 {moved} 本图集的目录迁移")
                        local_states, local_cat_counts = await asyncio.to_thread(
                            load_local_gallery_states, self.db_path
                        )

                if cat_entries:
                    await self._process_entries(cat_entries)

            if skipped_empty_cats:
                skipped_desc = ", ".join(str(c) for c in skipped_empty_cats)
                logger.info("EHentai", "scan", f"已跳过 {len(skipped_empty_cats)} 个空收藏夹: {skipped_desc}")

            if self.total_galleries == 0:
                logger.info("EHentai", "empty", "所选收藏夹中暂无图集")

        except (EHQuotaExhaustedError, EHBanError, EHAuthError) as critical_ex:
            logger.error("EHentai", "abort", str(critical_ex))
            if isinstance(critical_ex, EHAuthError):
                _emit("auth_error", {"kind": "cookies", "message": str(critical_ex)})
            return

    async def _resolve_single_gallery_url(self, target: str) -> str:
        if target.startswith(("http://", "https://")):
            return target
        if "/" in target:
            gid, tok = target.split("/", 1)
            return f"{self.base_url}/g/{gid.strip()}/{tok.strip()}/"
        return resolve_gallery_url_from_db(self.db_path, target)

    async def _crawl_gallery(self, entry: dict[str, Any]) -> None:
        await crawl_gallery(
            self,
            entry,
            parse_gallery_page=parse_gallery_page,
            classify_gallery_group=classify_gallery_group,
            emit_fn=_emit,
        )

    async def _download_gallery_archive(
        self,
        *,
        gid: str,
        token: str,
        abs_gal_dir: str,
        pad_width: int,
        archiver_url: str = "",
        archiver_key: str = "",
        image_quality: str | None = None,
    ) -> ArchiveDownloadResult:
        return await download_gallery_archive(
            self,
            gid=gid,
            token=token,
            abs_gal_dir=abs_gal_dir,
            pad_width=pad_width,
            archiver_url=archiver_url,
            archiver_key=archiver_key,
            image_quality=image_quality or self.image_quality,
        )

    async def _download_single_page(
        self,
        gid: str,
        pnum: int,
        pad_width: int,
        viewer_url: str,
        abs_gal_dir: str,
    ) -> tuple[str | None, int, str]:
        return await download_single_page(
            self,
            gid,
            pnum,
            pad_width,
            viewer_url,
            abs_gal_dir,
            parse_image_viewer_page=parse_image_viewer_page,
        )

    def _build_gallery_work(
        self,
        *,
        gid: str,
        title: str,
        title_jpn: str,
        gal_url: str,
        meta: dict[str, Any],
        tags: list[dict[str, str]],
        group_name: str,
        group_type: str,
        favcat: int,
        favcat_name: str,
        fav_dir: str,
        gal_dir_name: str,
        media_files: list[dict[str, Any]],
        count_stats: bool = True,
        download_completed: bool = False,
    ) -> dict[str, Any]:
        if count_stats:
            self.stats["tweets"] += 1
            self.stats["tags"] += len(tags)
        return build_gallery_work_record(
            library_path=self.library_path,
            gid=gid,
            title=title,
            title_jpn=title_jpn,
            gal_url=gal_url,
            meta=meta,
            tags=tags,
            group_name=group_name,
            group_type=group_type,
            favcat=favcat,
            favcat_name=favcat_name,
            fav_dir=fav_dir,
            gal_dir_name=gal_dir_name,
            media_files=media_files,
            download_completed=download_completed,
        )
