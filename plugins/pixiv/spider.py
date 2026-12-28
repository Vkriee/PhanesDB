"""
Pixiv 异步爬虫实现 (plugins/pixiv/spider.py)。

严格范围约束：
1. 按配置抓取「我的收藏 (bookmarks)」、「关注列表画师 (following)」与「配置名单中的指定画师作品 (illusts)」。
2. 存量旧图通过内存 `PixivDedupIndex` 按 PID 毫秒级查重跳过或硬链接/复制复用。
3. 新爬取作品完整 JSON 元数据（标题、正文、多语标签与译名、画师档案、createDate、分辨率、互动数据）实时无损入库。
4. 静态/多图遇 404 自动回退 `.png` / `.gif` 或请求 `/ajax/illust/{pid}/pages`；Ugoira 动图使用本机 ffmpeg 转码为 `.mp4`。
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from typing import Any, Callable
from urllib.parse import urlencode

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.abspath(os.path.join(_PLUGIN_DIR, "..", ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from core.creeper import BaseSpider, Request, logger
from core.plugin_sdk import resolve_plugin_library_path
from plugins.pixiv.dedup import PixivDedupIndex
from plugins.pixiv.parser import (
    _parse_iso_ts,
    _strip_html,
    build_creator_profile_payload,
    build_fallback_targets,
    build_work_record,
    filter_bookmark_works,
    parse_pixiv_tags,
    thumb_to_original_url,
)
from plugins.pixiv.ugoira import convert_ugoira_zip_to_mp4, convert_ugoira_zip_to_mp4_async
from plugins.pixiv.work_downloader import (
    download_static_work,
    download_ugoira_work,
    fetch_illust_pages_urls,
    process_works_batch,
)

__all__ = [
    "PixivBookmarksSpider",
    "PixivDedupIndex",
    "PixivIllustsSpider",
    "_BasePixivSpider",
    "_parse_iso_ts",
    "_strip_html",
    "build_fallback_targets",
    "convert_ugoira_zip_to_mp4",
    "convert_ugoira_zip_to_mp4_async",
    "fetch_following_uids",
    "fetch_following_uids_with_client",
    "filter_bookmark_works",
    "parse_pixiv_tags",
    "set_event_emitter",
    "thumb_to_original_url",
]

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


def _is_pixiv_auth_error_message(message: Any) -> bool:
    text = str(message or "").strip().lower()
    if not text:
        return False
    return any(
        kw in text
        for kw in ("ログイン", "login", "未登录", "请登录", "cookie", "auth", "認証", "认证")
    )


class _BasePixivSpider(BaseSpider):
    def __init__(
        self,
        uid: str,
        *,
        cfg: dict[str, Any],
        dedup: PixivDedupIndex,
        mode: str = "update",
        max_pages: int | None = None,
    ):
        super().__init__()
        self.uid = str(uid).strip()
        self.cfg = cfg
        self.dedup = dedup
        self.mode = mode
        self.max_pages = max_pages
        self.library_path = resolve_plugin_library_path(_PLUGIN_DIR, cfg)
        self.cookies_str = str(cfg.get("auth", {}).get("cookies") or "").strip()
        self.api_delay = max(0.05, float(cfg.get("crawler", {}).get("api_delay", 0.6)))
        self.ugoira_format = str(cfg.get("crawler", {}).get("ugoira_format", "mp4")).lower()
        self.update_stop_pages = max(1, int(cfg.get("crawler", {}).get("update_stop_pages", 1)))

        self.display_name = self.uid
        self.folder_rel = ""
        self.target_dir = ""
        self.current_page_num = 0
        self._start_time = 0.0
        self._ugoira_sem = asyncio.Semaphore(2)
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

    def _api_headers(self) -> dict[str, str]:
        return {
            "Referer": "https://www.pixiv.net/",
            "Accept": "application/json, text/plain, */*",
            "Cookie": self.cookies_str,
        }

    def _img_headers(self) -> dict[str, str]:
        return {
            "Referer": "https://www.pixiv.net/",
            "Cookie": self.cookies_str,
        }

    def _fetch_json_sync_or_req(self, url: str) -> Request:
        raise NotImplementedError

    async def _fetch_user_profile(self, downloader) -> None:
        url = f"https://www.pixiv.net/ajax/user/{self.uid}?full=1&lang=zh"
        req = downloader.build_request("GET", url, headers=self._api_headers())
        resp = await downloader.send(req)
        if resp.status_code != 200:
            if resp.status_code in (401, 403):
                _emit(
                    "auth_error",
                    {
                        "kind": "cookies",
                        "reason": f"http_{resp.status_code}",
                        "message": f"Pixiv 认证失败 (HTTP {resp.status_code})，请更新 Cookies",
                    },
                )
            raise RuntimeError(f"获取 Pixiv 用户档案失败 (HTTP {resp.status_code})，请检查 Cookies 是否过期")
        payload = resp.json()
        if payload.get("error"):
            err_msg = str(payload.get("message") or "")
            if _is_pixiv_auth_error_message(err_msg):
                _emit(
                    "auth_error",
                    {
                        "kind": "cookies",
                        "reason": "api_auth_error",
                        "message": f"Pixiv 登录态失效: {err_msg}",
                    },
                )
            raise RuntimeError(f"Pixiv 接口返回错误: {payload.get('message') or payload}")
        body = payload.get("body") or {}
        self.display_name = str(body.get("name") or self.uid).strip() or self.uid
        self.folder_rel, self.target_dir = self.dedup.ensure_user_folder(
            self.library_path, self.uid, self.display_name
        )
        _emit(
            "creator_profile",
            build_creator_profile_payload(
                uid=self.uid,
                display_name=self.display_name,
                body=body,
                library_path=self.library_path,
                folder_rel=self.folder_rel,
            ),
        )

    def _build_work_record(
        self,
        work: dict[str, Any],
        media_files: list[dict[str, Any]],
        tag_translations: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        record, tag_count = build_work_record(
            work=work,
            media_files=media_files,
            uid=self.uid,
            display_name=self.display_name,
            library_path=self.library_path,
            folder_rel=self.folder_rel,
            tag_translations=tag_translations,
        )
        self.stats["tags"] += tag_count
        self.stats["tweets"] += 1
        return record

    def _emit_saved_file(self, rel_path: str, file_size: int) -> None:
        _emit(
            "file_saved",
            {
                "source": "pixiv",
                "library_root": self.library_path,
                "rel_path": rel_path.replace("\\", "/"),
                "file_size": file_size,
                "creator_handle": self.uid,
            },
        )

    async def _process_works_batch(
        self,
        works: list[dict[str, Any]],
        downloader,
        tag_translations: dict[str, Any] | None = None,
    ) -> int:
        """处理一批 Pixiv 作品，返回本批中新增下载/复用的作品数量。"""
        return await process_works_batch(self, works, downloader, tag_translations, _emit)

    async def _download_static_work(
        self,
        work: dict[str, Any],
        downloader,
        pending_db_works: list[dict[str, Any]],
        tag_translations: dict[str, Any] | None,
    ) -> None:
        await download_static_work(self, work, downloader, pending_db_works, tag_translations, _emit)

    async def _fetch_illust_pages_urls(self, pid: str, downloader) -> list[str]:
        return await fetch_illust_pages_urls(self, pid, downloader)

    async def _download_ugoira_work(
        self,
        work: dict[str, Any],
        downloader,
        pending_db_works: list[dict[str, Any]],
        tag_translations: dict[str, Any] | None,
    ) -> None:
        await download_ugoira_work(self, work, downloader, pending_db_works, tag_translations, _emit)


class PixivBookmarksSpider(_BasePixivSpider):
    def __init__(self, uid: str, *, rest: str = "show", **kwargs: Any):
        super().__init__(uid, **kwargs)
        self.rest = rest
        self.name = f"Bookmarks:{uid}:{rest}"

    def init(self):
        return self._run()

    async def _run(self) -> None:
        self._start_time = time.monotonic()
        downloader = self._downloader
        await self._fetch_user_profile(downloader)

        offset = 0
        limit = 100
        consecutive_existing_pages = 0
        page_num = 0

        while True:
            page_num += 1
            self.current_page_num = page_num
            if self.max_pages and page_num > self.max_pages:
                break

            params = urlencode(
                {"tag": "", "offset": offset, "limit": limit, "rest": self.rest, "lang": "zh"}
            )
            url = f"https://www.pixiv.net/ajax/user/{self.uid}/illusts/bookmarks?{params}"
            req = downloader.build_request("GET", url, headers=self._api_headers())
            resp = await downloader.send(req)
            if resp.status_code != 200:
                if resp.status_code in (401, 403):
                    _emit(
                        "auth_error",
                        {
                            "kind": "cookies",
                            "reason": f"http_{resp.status_code}",
                            "message": f"Pixiv 收藏接口认证失败 (HTTP {resp.status_code})，请更新 Cookies",
                        },
                    )
                logger.warning("PixivBookmarks", "fetch", f"收藏页 HTTP {resp.status_code}: offset={offset}")
                break

            data = resp.json()
            if data.get("error"):
                err_msg = str(data.get("message") or "")
                if _is_pixiv_auth_error_message(err_msg):
                    _emit(
                        "auth_error",
                        {
                            "kind": "cookies",
                            "reason": "api_auth_error",
                            "message": f"Pixiv 登录态失效: {err_msg}",
                        },
                    )
                logger.warning("PixivBookmarks", "api", f"接口返回错误: {data.get('message')}")
                break

            body = data.get("body") or {}
            raw_works = body.get("works") or []
            if not raw_works:
                break

            valid_works = filter_bookmark_works(raw_works)
            tag_trans = body.get("tagTranslation") if isinstance(body.get("tagTranslation"), dict) else {}
            new_cnt = await self._process_works_batch(valid_works, downloader, tag_trans)

            if self.mode == "update":
                if new_cnt == 0:
                    consecutive_existing_pages += 1
                    if consecutive_existing_pages >= self.update_stop_pages:
                        logger.info("PixivBookmarks", "pacing", f"UID {self.uid} ({self.rest}) 连续 {consecutive_existing_pages} 页均已存在，增量停止翻页")
                        break
                else:
                    consecutive_existing_pages = 0

            if len(raw_works) < limit:
                break
            offset += limit
            await asyncio.sleep(self.api_delay)


class PixivIllustsSpider(_BasePixivSpider):
    def __init__(self, uid: str, **kwargs: Any):
        super().__init__(uid, **kwargs)
        self.name = f"Illusts:{uid}"

    def init(self):
        return self._run()

    async def _run(self) -> None:
        self._start_time = time.monotonic()
        downloader = self._downloader
        await self._fetch_user_profile(downloader)

        all_url = f"https://www.pixiv.net/ajax/user/{self.uid}/profile/all?lang=zh"
        req = downloader.build_request("GET", all_url, headers=self._api_headers())
        resp = await downloader.send(req)
        if resp.status_code != 200:
            if resp.status_code in (401, 403):
                _emit(
                    "auth_error",
                    {
                        "kind": "cookies",
                        "reason": f"http_{resp.status_code}",
                        "message": f"Pixiv 作品列表接口认证失败 (HTTP {resp.status_code})，请更新 Cookies",
                    },
                )
            logger.warning("PixivIllusts", "fetch", f"获取画师作品列表失败 HTTP {resp.status_code}: {self.uid}")
            return
        body = (resp.json() or {}).get("body") or {}
        illusts_obj = body.get("illusts")
        if not isinstance(illusts_obj, dict) or not illusts_obj:
            logger.info("PixivIllusts", "empty", f"画师 {self.display_name}({self.uid}) 暂无插画作品")
            return

        all_pids = sorted(illusts_obj.keys(), key=lambda x: int(x) if x.isdigit() else 0, reverse=True)
        batch_size = max(10, min(100, int(self.cfg.get("crawler", {}).get("illust_batch_size", 48))))
        consecutive_existing_batches = 0
        page_num = 0

        for start_i in range(0, len(all_pids), batch_size):
            page_num += 1
            self.current_page_num = page_num
            if self.max_pages and page_num > self.max_pages:
                break

            chunk = all_pids[start_i : start_i + batch_size]
            ids_qs = "&".join(f"ids%5B%5D={pid}" for pid in chunk)
            url = (
                f"https://www.pixiv.net/ajax/user/{self.uid}/profile/illusts"
                f"?is_first_page=1&work_category=illust&lang=zh&{ids_qs}"
            )
            breq = downloader.build_request("GET", url, headers=self._api_headers())
            bresp = await downloader.send(breq)
            if bresp.status_code != 200:
                if bresp.status_code in (401, 403):
                    _emit(
                        "auth_error",
                        {
                            "kind": "cookies",
                            "reason": f"http_{bresp.status_code}",
                            "message": f"Pixiv 批量作品接口认证失败 (HTTP {bresp.status_code})，请更新 Cookies",
                        },
                    )
                    logger.warning("PixivIllusts", "batch", f"批量拉取作品认证失败 HTTP {bresp.status_code}，中止任务")
                    break
                logger.warning("PixivIllusts", "batch", f"批量拉取作品失败 HTTP {bresp.status_code}")
                continue

            bdata = bresp.json()
            bbody = bdata.get("body") or {}
            works_dict = bbody.get("works") or {}
            tag_trans = bbody.get("tagTranslation") if isinstance(bbody.get("tagTranslation"), dict) else {}
            works_list = [works_dict[pid] for pid in chunk if isinstance(works_dict.get(pid), dict)]
            new_cnt = await self._process_works_batch(works_list, downloader, tag_trans)

            if self.mode == "update":
                if new_cnt == 0:
                    consecutive_existing_batches += 1
                    if consecutive_existing_batches >= self.update_stop_pages:
                        logger.info("PixivIllusts", "pacing", f"画师 {self.display_name}({self.uid}) 连续 {consecutive_existing_batches} 批均已存在，增量停止")
                        break
                else:
                    consecutive_existing_batches = 0

            await asyncio.sleep(self.api_delay)


class _HttpxDownloaderAdapter:
    """轻量 httpx.AsyncClient 适配器，复用 fetch_following_uids 分页与熔断逻辑。"""

    def __init__(self, client: Any) -> None:
        self._client = client

    def build_request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return {"method": method, "url": url, "headers": dict(headers or {})}

    async def send(self, req: dict[str, Any]) -> Any:
        return await self._client.request(
            req["method"],
            req["url"],
            headers=req.get("headers"),
        )


async def fetch_following_uids_with_client(
    uid: str,
    *,
    cookies_str: str,
    client: Any,
    api_delay: float = 0.6,
    rests: tuple[str, ...] = ("show", "hide"),
    max_pages_per_rest: int = 500,
    meta_out: dict[str, Any] | None = None,
) -> list[str]:
    """使用现成 httpx.AsyncClient 拉取当前账号关注画师 UID（复用公共分页逻辑）。"""
    return await fetch_following_uids(
        uid,
        cookies_str=cookies_str,
        downloader=_HttpxDownloaderAdapter(client),
        api_delay=api_delay,
        rests=rests,
        max_pages_per_rest=max_pages_per_rest,
        meta_out=meta_out,
    )


async def fetch_following_uids(
    uid: str,
    *,
    cookies_str: str,
    downloader: Any,
    api_delay: float = 0.6,
    rests: tuple[str, ...] = ("show", "hide"),
    max_pages_per_rest: int = 500,
    meta_out: dict[str, Any] | None = None,
) -> list[str]:
    """分页拉取当前账号关注画师 UID（默认同时覆盖公开关注 show 与悄悄关注 hide）。"""
    owner_uid = str(uid or "").strip()
    if not owner_uid:
        return []

    headers = {
        "Referer": "https://www.pixiv.net/",
        "Accept": "application/json, text/plain, */*",
        "Cookie": str(cookies_str or "").strip(),
    }
    delay = max(0.05, float(api_delay))
    limit = 100
    result: list[str] = []
    seen: set[str] = {owner_uid}
    had_success = False
    auth_failed = False
    last_error = ""

    for rest in rests:
        offset = 0
        page_num = 0
        rest_added = 0
        while page_num < max_pages_per_rest:
            page_num += 1
            params = urlencode(
                {
                    "offset": offset,
                    "limit": limit,
                    "rest": rest,
                    "tag": "",
                    "acceptingRequests": 0,
                    "lang": "zh",
                }
            )
            url = f"https://www.pixiv.net/ajax/user/{owner_uid}/following?{params}"
            try:
                req = downloader.build_request("GET", url, headers=headers)
                resp = await downloader.send(req)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_error = f"网络请求异常 ({type(exc).__name__})"
                logger.warning(
                    "PixivFollowing",
                    "fetch",
                    f"拉取关注列表失败 ({rest}, offset={offset}): {type(exc).__name__}",
                )
                break

            if resp.status_code != 200:
                if resp.status_code in (401, 403):
                    auth_failed = True
                    last_error = f"登录态已失效 (HTTP {resp.status_code})"
                    _emit(
                        "auth_error",
                        {
                            "kind": "cookies",
                            "reason": f"http_{resp.status_code}",
                            "message": f"Pixiv 关注列表认证失败 (HTTP {resp.status_code})，请更新 Cookies",
                        },
                    )
                else:
                    last_error = f"Pixiv 接口返回 HTTP {resp.status_code}"
                logger.warning(
                    "PixivFollowing",
                    "fetch",
                    f"关注列表 HTTP {resp.status_code} ({rest}, offset={offset})",
                )
                break

            try:
                data = resp.json()
            except Exception as exc:
                last_error = f"响应解析失败 ({type(exc).__name__})"
                logger.warning(
                    "PixivFollowing",
                    "parse",
                    f"关注列表 JSON 解析失败 ({rest}, offset={offset}): {type(exc).__name__}",
                )
                break

            if not isinstance(data, dict) or data.get("error"):
                msg = data.get("message") if isinstance(data, dict) else "invalid payload"
                if _is_pixiv_auth_error_message(msg):
                    auth_failed = True
                last_error = str(msg or "接口返回错误")
                logger.warning("PixivFollowing", "api", f"关注列表接口返回错误 ({rest}): {msg}")
                break

            body = data.get("body")
            if not isinstance(body, dict):
                last_error = "接口返回数据结构异常"
                break
            had_success = True
            raw_users = body.get("users")
            if not isinstance(raw_users, list) or not raw_users:
                break

            page_added = 0
            for item in raw_users:
                if not isinstance(item, dict):
                    continue
                target_uid = str(item.get("userId") or "").strip()
                if target_uid.isdigit() and target_uid not in seen:
                    seen.add(target_uid)
                    result.append(target_uid)
                    page_added += 1
                    rest_added += 1

            offset += len(raw_users)
            total_raw = body.get("total")
            try:
                total = int(total_raw) if total_raw is not None else 0
            except (TypeError, ValueError):
                total = 0

            if page_added == 0:
                break
            if total > 0 and offset >= total:
                break
            if total <= 0 and len(raw_users) < limit:
                break

            await asyncio.sleep(delay)

        logger.info("PixivFollowing", "done", f"已获取关注画师 ({rest}): 新增 {rest_added} 位")

    if isinstance(meta_out, dict):
        meta_out.update(
            {
                "had_success": had_success,
                "auth_failed": auth_failed,
                "last_error": last_error,
            }
        )
    return result
