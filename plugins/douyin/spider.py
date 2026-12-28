"""抖音爬虫任务编排：多收藏夹分组与目标创作者增量/遍历采集 (plugins/douyin/spider.py)。"""

from __future__ import annotations

import asyncio
import os
import random
import time

from core.creeper import logger

try:
    from . import config
    from .chrome import chrome
    from .fav_sync import (
        load_douyin_local_favorite_state,
        reconcile_douyin_collection_renames,
        reconcile_douyin_custom_collection_moves,
        reconcile_douyin_uncategorized_moves,
    )
    from .library_index import Library, build_collection_rel_path, build_creator_folder_name
    from .media_pipeline import build_creator_profile_payload, process_works_batch
    from .models import DouyinCollection
    from .parser import parse_aweme_list_response, parse_other_profile, parse_self_profile
    from .spider_common import (
        _BaseDouyinSpider,
        emit,
        flush_pending_moves,
        flush_pending_unfavorites,
        set_event_emitter,
    )
    from .tab_controller import DouyinTab, RE_AWEME_POST, RE_LIST_COLLECTION
    from .tab_listener import run_listening_loop
except ImportError:
    import config
    from chrome import chrome
    from fav_sync import (
        load_douyin_local_favorite_state,
        reconcile_douyin_collection_renames,
        reconcile_douyin_custom_collection_moves,
        reconcile_douyin_uncategorized_moves,
    )
    from library_index import Library, build_collection_rel_path, build_creator_folder_name
    from media_pipeline import build_creator_profile_payload, process_works_batch
    from models import DouyinCollection
    from parser import parse_aweme_list_response, parse_other_profile, parse_self_profile
    from spider_common import (
        _BaseDouyinSpider,
        emit,
        flush_pending_moves,
        flush_pending_unfavorites,
        set_event_emitter,
    )
    from tab_controller import DouyinTab, RE_AWEME_POST, RE_LIST_COLLECTION
    from tab_listener import run_listening_loop

__all__ = [
    "CreatorSpider",
    "FavoritesSpider",
    "flush_pending_unfavorites",
    "set_event_emitter",
]


class FavoritesSpider(_BaseDouyinSpider):
    """抓取已登录账号的多收藏夹分组与（可选）未归类默认收藏，开局优先清空待办取消收藏队列。"""

    def __init__(
        self,
        *,
        only_collects_id: str | None = None,
        max_pages: int | None = None,
        api_client: object | None = None,
    ) -> None:
        label = f"收藏夹:{only_collects_id}" if only_collects_id else "收藏夹"
        super().__init__(label, max_pages=max_pages)
        self.only_collects_id = (only_collects_id or "").strip() or None
        self.skip_aweme_ids: set[str] = set()
        self.api_client = api_client
        self._api_active = False

    def init(self):
        return self._run()

    def _is_api_mode(self) -> bool:
        return self.api_client is not None and getattr(config, "crawl_mode", "browser") == "api"

    async def _fetch_collection_page(
        self,
        tab: DouyinTab | None,
        collects_id: str,
        *,
        cursor: int,
        count: int,
    ) -> tuple[int, dict | None, str]:
        if self._is_api_mode():
            return await self.api_client.get_collects_video_list_page(collects_id, cursor=cursor, count=count)  # type: ignore[union-attr]
        assert tab is not None
        return await chrome.fetch_collection_videos_page(tab, collects_id, cursor=cursor, count=count)

    async def _crawl_single_collection(
        self,
        tab: DouyinTab | None,
        col: DouyinCollection,
        *,
        categorized_ids: set[str],
        local_fav_by_aweme: dict[str, list[tuple[str, int]]] | None = None,
        suspect_old_handles: set[str] | None = None,
        relocate_skip_ids: set[str] | None = None,
        allow_early_stop: bool = True,
    ) -> tuple[set[str], bool]:
        handle = f"favorites_{col.collects_id}"
        folder_rel = build_collection_rel_path(col.name, fallback=col.collects_id)
        subpath = os.path.join(config.library_path, *folder_rel.split("/"))
        Library.register_dir(subpath, handle=handle)

        self.active_label = f"收藏夹: {col.name}"
        self.current_page_num = 0
        emit(
            "creator_profile",
            build_creator_profile_payload(
                handle=handle,
                display_name=col.name,
                external_id=col.collects_id,
                avatar_url=col.cover_url,
                folder_rel_path=folder_rel,
                library_root=config.library_path,
                group_name="收藏夹",
                group_type="favorites",
                favcat_name=col.name,
            ),
        )

        cursor = 0
        seen_ids: set[str] = set()
        consecutive_existing = 0
        stop_batches = max(1, int(getattr(config, "update_stop_batches", 2)))
        is_update = config.run_mode == config.MODE_UPDATE
        vq = getattr(config, "video_quality", "orig")
        allow_downgrade = bool(getattr(config, "allow_quality_downgrade", True))
        scroll_delay = max(0.3, float(getattr(config, "scroll_delay", 1.8)))
        is_complete = False
        eff_skip_ids = set(self.skip_aweme_ids) | set(relocate_skip_ids or set())

        page_idx = 0
        while True:
            await self.wait_queue_backpressure()
            page_idx += 1
            self.current_page_num = page_idx
            status, body, err = await self._fetch_collection_page(tab, col.collects_id, cursor=cursor, count=10)
            if status in (401, 403):
                msg = f"收藏夹 [{col.name}] 返回 HTTP {status}（登录失效或触发风控），中止该收藏夹"
                emit("auth_error", {"kind": "browser", "reason": f"http_{status}", "message": msg})
                logger.warning(self.name, "rate_limit", msg)
                break
            if status != 200 or body is None:
                logger.warning(self.name, "collects", f"收藏夹 [{col.name}] 第 {page_idx} 页失败 (HTTP {status}, {err})")
                break

            page = parse_aweme_list_response(body, video_quality=vq, allow_quality_downgrade=allow_downgrade)
            if not page.ok:
                logger.warning(self.name, "collects", f"收藏夹 [{col.name}] status_code={page.status_code}")
                break

            fresh = [w for w in page.works if w.aweme_id not in seen_ids]
            uncat_candidates: set[str] = set()
            for w in fresh:
                seen_ids.add(w.aweme_id)
                categorized_ids.add(w.aweme_id)
                if local_fav_by_aweme:
                    for old_h, _wid in local_fav_by_aweme.get(w.aweme_id, ()):
                        if old_h == "favorites":
                            uncat_candidates.add(w.aweme_id)
                        elif old_h.startswith("favorites_") and old_h != handle and suspect_old_handles is not None:
                            suspect_old_handles.add(old_h)

            if fresh:
                moved_uncat = 0
                if uncat_candidates:
                    moved_uncat = await asyncio.to_thread(
                        reconcile_douyin_uncategorized_moves,
                        config.DB_PATH,
                        config.library_path,
                        target_col=col,
                        remote_aweme_ids=uncat_candidates,
                        skip_aweme_ids=eff_skip_ids,
                        emit_fn=emit,
                    )
                    if moved_uncat > 0 and local_fav_by_aweme:
                        for aid in uncat_candidates:
                            entries = local_fav_by_aweme.get(aid)
                            if entries:
                                local_fav_by_aweme[aid] = [(h, wid) for h, wid in entries if h != "favorites"]

                res = await process_works_batch(
                    self,
                    fresh,
                    creator_handle=handle,
                    creator_display_name=col.name,
                    subpath=subpath,
                    folder_rel_path=folder_rel,
                    library_root=config.library_path,
                    emit_fn=emit,
                    creator_group_name="收藏夹",
                    creator_group_type="favorites",
                    creator_favcat_name=col.name,
                    skip_aweme_ids=self.skip_aweme_ids,
                )
                if allow_early_stop and is_update and res["non_top_total"] > 0:
                    if res["non_top_with_new"] == 0 and moved_uncat == 0:
                        consecutive_existing += 1
                        if consecutive_existing >= stop_batches:
                            logger.info(self.name, "update", f"收藏夹 [{col.name}] 连续 {consecutive_existing} 页已存在，早停")
                            break
                    else:
                        consecutive_existing = 0

            self._sync_blocked_count()
            if not page.has_more:
                is_complete = True
                break
            if self.max_pages is not None and page_idx >= self.max_pages:
                break
            if page.cursor <= cursor and page.raw_count == 0:
                is_complete = True
                break
            cursor = page.cursor if page.cursor > cursor else (cursor + max(1, page.raw_count))
            if not self._is_api_mode():
                await asyncio.sleep(random.uniform(scroll_delay * 0.65, scroll_delay * 1.15))

        return seen_ids, is_complete

    async def _fetch_collection_remote_ids_full(
        self,
        tab: DouyinTab | None,
        col: DouyinCollection,
    ) -> tuple[set[str], bool]:
        """纯元数据翻页确认单个收藏夹完整远端 aweme_id 集合（不触发媒体下载），用于增量模式下精准校验跨夹移动。"""
        cursor = 0
        seen_ids: set[str] = set()
        vq = getattr(config, "video_quality", "orig")
        allow_downgrade = bool(getattr(config, "allow_quality_downgrade", True))
        scroll_delay = max(0.3, float(getattr(config, "scroll_delay", 1.8)))

        while True:
            status, body, _err = await self._fetch_collection_page(tab, col.collects_id, cursor=cursor, count=20)
            if status != 200 or body is None:
                return seen_ids, False
            page = parse_aweme_list_response(body, video_quality=vq, allow_quality_downgrade=allow_downgrade)
            if not page.ok:
                return seen_ids, False
            for w in page.works:
                if w.aweme_id:
                    seen_ids.add(w.aweme_id)
            if not page.has_more:
                return seen_ids, True
            if page.cursor <= cursor and page.raw_count == 0:
                return seen_ids, True
            cursor = page.cursor if page.cursor > cursor else (cursor + max(1, page.raw_count))
            if not self._is_api_mode():
                await asyncio.sleep(random.uniform(scroll_delay * 0.5, scroll_delay * 0.85))

    async def _crawl_uncategorized_favorites(self, tab: DouyinTab | None, *, categorized_ids: set[str]) -> None:
        handle = "favorites"
        folder_rel = build_collection_rel_path("默认收藏", fallback="默认收藏")
        subpath = os.path.join(config.library_path, *folder_rel.split("/"))
        Library.register_dir(subpath, handle=handle)

        self.active_label = "收藏夹: 默认收藏"
        self.current_page_num = 0
        emit(
            "creator_profile",
            build_creator_profile_payload(
                handle=handle,
                display_name="默认收藏",
                folder_rel_path=folder_rel,
                library_root=config.library_path,
                group_name="收藏夹",
                group_type="favorites",
                favcat_name="默认收藏",
            ),
        )

        consecutive_existing = 0
        stop_batches = max(1, int(getattr(config, "update_stop_batches", 2)))
        is_update = config.run_mode == config.MODE_UPDATE

        if self._is_api_mode():
            cursor, seen_ids, page_idx = 0, set(), 0
            vq = getattr(config, "video_quality", "orig")
            allow_downgrade = bool(getattr(config, "allow_quality_downgrade", True))
            while True:
                await self.wait_queue_backpressure()
                page_idx += 1
                self.current_page_num = page_idx
                status, body, err = await self.api_client.get_listcollection_page(cursor=cursor, count=20)  # type: ignore[union-attr]
                if status != 200 or body is None:
                    logger.warning(self.name, "collects", f"默认收藏第 {page_idx} 页失败 (HTTP {status}, {err})")
                    break
                page = parse_aweme_list_response(body, video_quality=vq, allow_quality_downgrade=allow_downgrade)
                if not page.ok:
                    logger.warning(self.name, "collects", f"默认收藏 status_code={page.status_code}")
                    break
                fresh = [w for w in page.works if w.aweme_id not in seen_ids]
                seen_ids.update(w.aweme_id for w in fresh)
                uncategorized = [w for w in fresh if w.aweme_id not in categorized_ids]
                if uncategorized:
                    res = await process_works_batch(
                        self, uncategorized, creator_handle=handle, creator_display_name="默认收藏",
                        subpath=subpath, folder_rel_path=folder_rel, library_root=config.library_path,
                        emit_fn=emit, creator_group_name="收藏夹", creator_group_type="favorites",
                        creator_favcat_name="默认收藏", skip_aweme_ids=self.skip_aweme_ids,
                    )
                    if is_update and res["non_top_total"] > 0:
                        if res["non_top_with_new"] == 0:
                            consecutive_existing += 1
                            if consecutive_existing >= stop_batches:
                                logger.info(self.name, "update", f"默认收藏连续 {consecutive_existing} 页已存在，增量早停")
                                break
                        else:
                            consecutive_existing = 0
                if not page.has_more or (self.max_pages is not None and page_idx >= self.max_pages):
                    break
                if page.cursor <= cursor and page.raw_count == 0:
                    break
                cursor = page.cursor if page.cursor > cursor else (cursor + max(1, page.raw_count))
            return

        assert tab is not None
        async for fresh, _page in run_listening_loop(
            tab,
            video_quality=getattr(config, "video_quality", "orig"),
            allow_quality_downgrade=bool(getattr(config, "allow_quality_downgrade", True)),
            max_pages=self.max_pages,
            owner=self.name,
            before_next_page=self.wait_queue_backpressure,
        ):
            self.current_page_num += 1
            uncategorized = [w for w in fresh if w.aweme_id not in categorized_ids]
            if uncategorized:
                res = await process_works_batch(
                    self,
                    uncategorized,
                    creator_handle=handle,
                    creator_display_name="默认收藏",
                    subpath=subpath,
                    folder_rel_path=folder_rel,
                    library_root=config.library_path,
                    emit_fn=emit,
                    creator_group_name="收藏夹",
                    creator_group_type="favorites",
                    creator_favcat_name="默认收藏",
                    skip_aweme_ids=self.skip_aweme_ids,
                )
                if is_update and res["non_top_total"] > 0:
                    if res["non_top_with_new"] == 0:
                        consecutive_existing += 1
                        if consecutive_existing >= stop_batches:
                            logger.info(self.name, "update", f"默认收藏连续 {consecutive_existing} 页已存在，增量早停")
                            break
                    else:
                        consecutive_existing = 0
            self._sync_blocked_count()

    async def _run_collections_flow(self, tab: DouyinTab | None, *, self_uid: str, collections: list[DouyinCollection]) -> None:
        if self._is_api_mode():
            api = self.api_client
            self.skip_aweme_ids = await flush_pending_unfavorites(
                None, uid=self_uid,  # type: ignore[arg-type]
                uncollect_fn=lambda _t, aid, aweme_type=0, uid="": api.uncollect_aweme(aid, aweme_type=aweme_type, uid=uid),  # type: ignore[union-attr]
            )
            await flush_pending_moves(
                None,  # type: ignore[arg-type]
                move_fn=lambda _t, aid, to_collects_id, to_collects_name, from_collects_id="": api.move_aweme_to_collect(  # type: ignore[union-attr]
                    aid, to_collects_id=to_collects_id, to_collects_name=to_collects_name, from_collects_id=from_collects_id,
                ),
            )
        else:
            assert tab is not None
            self.skip_aweme_ids = await flush_pending_unfavorites(tab, uid=self_uid)
            await flush_pending_moves(tab)
            collections = await chrome.fetch_all_collections(tab)
            if not collections and tab.passive_collects:
                collections = list(tab.passive_collects)
        pending_move_ids = {
            str(it.get("aweme_id") or "").strip()
            for it in config.load_pending_moves()
            if str(it.get("aweme_id") or "").strip()
        }
        relocate_skip_ids = set(self.skip_aweme_ids) | pending_move_ids
        if self._is_api_mode():
            collections = await self.api_client.fetch_all_collections()  # type: ignore[union-attr]
        if collections:
            config.persist_known_collects(
                [{"id": c.collects_id, "name": c.name, "total_number": c.total_number, "cover_url": c.cover_url} for c in collections]
            )
            emit("collects_synced", {"count": len(collections), "status_text": f"已同步 {len(collections)} 个收藏夹分组"})
            logger.info(self.name, "collects", f"发现 {len(collections)} 个自定义收藏夹分组")
            await asyncio.to_thread(reconcile_douyin_collection_renames, config.DB_PATH, config.library_path, collections, emit)

        local_fav_state = await asyncio.to_thread(load_douyin_local_favorite_state, config.DB_PATH)
        local_by_handle = local_fav_state.get("by_handle") or {}
        local_by_aweme = local_fav_state.get("by_aweme") or {}
        disabled = set(getattr(config, "disabled_collects_ids", set()))
        enabled_cols: list[DouyinCollection] = []
        for col in collections:
            if self.only_collects_id and col.collects_id != self.only_collects_id:
                continue
            if not self.only_collects_id and col.collects_id in disabled:
                logger.info(self.name, "collects", f"已关闭收藏夹 [{col.name}]，跳过")
                continue
            enabled_cols.append(col)

        collections_by_handle = {f"favorites_{c.collects_id}": c for c in enabled_cols}
        suspect_old_handles = {
            f"favorites_{c.collects_id}"
            for c in enabled_cols
            if not self.only_collects_id and c.total_number > 0 and len(local_by_handle.get(f"favorites_{c.collects_id}", {})) > c.total_number
        }
        categorized_ids: set[str] = set()
        remote_ids_by_handle: dict[str, set[str]] = {}
        complete_handles: set[str] = set()
        for col in enabled_cols:
            h = f"favorites_{col.collects_id}"
            col_seen, is_complete = await self._crawl_single_collection(
                tab, col, categorized_ids=categorized_ids, local_fav_by_aweme=local_by_aweme,
                suspect_old_handles=suspect_old_handles, relocate_skip_ids=relocate_skip_ids,
                allow_early_stop=(h not in suspect_old_handles),
            )
            remote_ids_by_handle[h] = col_seen
            if is_complete:
                complete_handles.add(h)

        if not self.only_collects_id:
            if self.max_pages is None:
                for sh in sorted(suspect_old_handles):
                    if sh in complete_handles or sh not in collections_by_handle:
                        continue
                    full_ids, ok_complete = await self._fetch_collection_remote_ids_full(tab, collections_by_handle[sh])
                    if ok_complete:
                        remote_ids_by_handle[sh] = full_ids
                        categorized_ids.update(full_ids)
                        complete_handles.add(sh)
            if complete_handles:
                await asyncio.to_thread(
                    reconcile_douyin_custom_collection_moves, config.DB_PATH, config.library_path,
                    collections_by_handle=collections_by_handle, remote_ids_by_handle=remote_ids_by_handle,
                    complete_handles=complete_handles, skip_aweme_ids=relocate_skip_ids, emit_fn=emit,
                )
        if not self.only_collects_id and getattr(config, "crawl_uncategorized_favorites", True) and "__uncategorized__" not in disabled:
            await self._crawl_uncategorized_favorites(tab, categorized_ids=categorized_ids)

    async def _run(self) -> None:
        self._start_time = time.monotonic()
        if self._is_api_mode():
            self._api_active = True
            try:
                status, body, _err = await self.api_client.get_self_profile()  # type: ignore[union-attr]
                prof = parse_self_profile(body) if (status == 200 and body is not None) else None
                if prof is not None:
                    config.persist_auth_state(
                        uid=prof.uid, sec_uid=prof.sec_uid, account_name=prof.nickname,
                        account_status=f"已登录 ({prof.nickname})" if prof.nickname else "已登录",
                    )
                await self._run_collections_flow(None, self_uid=(prof.uid if prof else "") or config.auth_uid, collections=[])
            finally:
                self._api_active = False
            return

        tab = await chrome.get_tab()
        self._tab = tab
        try:
            url = "https://www.douyin.com/user/self?showTab=favorite_collection"
            logger.info(self.name, "navigate", "正在打开抖音收藏页面...")
            await tab.navigate(url, patterns=[RE_LIST_COLLECTION], settle_sec=1.5)
            try:
                await asyncio.wait_for(tab.self_profile_ready.wait(), timeout=6.0)
            except asyncio.TimeoutError:
                pass
            if tab.self_profile is not None:
                config.persist_auth_state(
                    uid=tab.self_profile.uid, sec_uid=tab.self_profile.sec_uid,
                    account_name=tab.self_profile.nickname,
                    account_status=f"已登录 ({tab.self_profile.nickname})" if tab.self_profile.nickname else "已登录",
                )
            self_uid = (tab.self_profile.uid if tab.self_profile else "") or config.auth_uid
            await self._run_collections_flow(tab, self_uid=self_uid, collections=[])
        finally:
            self._sync_blocked_count()
            self._tab = None
            await chrome.release_tab(tab)


class CreatorSpider(_BaseDouyinSpider):
    """抓取指定抖音创作者（sec_user_id）的全部/增量作品列表。"""

    def __init__(
        self,
        sec_user_id: str,
        *,
        max_pages: int | None = None,
        flush_pending_first: bool = False,
        api_client: object | None = None,
    ) -> None:
        clean_uid = config.normalize_sec_user_id(sec_user_id) or str(sec_user_id).strip()
        super().__init__(clean_uid, max_pages=max_pages)
        self.sec_user_id = clean_uid
        self.flush_pending_first = flush_pending_first
        self.skip_aweme_ids: set[str] = set()
        self.api_client = api_client
        self._api_active = False

    def init(self):
        return self._run()

    def _is_api_mode(self) -> bool:
        return self.api_client is not None and getattr(config, "crawl_mode", "browser") == "api"

    def _prepare_creator_profile(self, prof: object | None) -> tuple[str, str, str]:
        nickname = (getattr(prof, "nickname", "") if prof else "") or self.sec_user_id
        self.active_label = f"创作者: {nickname}"
        folder_name = build_creator_folder_name(nickname, self.sec_user_id)
        target_subpath = os.path.join(config.library_path, folder_name)
        existing_dir = Library.find_creator_dir(self.sec_user_id)
        if existing_dir and os.path.isdir(existing_dir):
            subpath = Library.rename_dir(existing_dir, target_subpath, self.sec_user_id)
            folder_rel = os.path.basename(subpath)
        else:
            subpath = target_subpath
            folder_rel = folder_name
            Library.register_dir(subpath, handle=self.sec_user_id)
        emit(
            "creator_profile",
            build_creator_profile_payload(
                handle=self.sec_user_id, display_name=nickname,
                external_id=getattr(prof, "uid", "") if prof else "",
                bio=getattr(prof, "bio", "") if prof else "",
                avatar_url=getattr(prof, "avatar_url", "") if prof else "",
                followers_count=getattr(prof, "followers_count", 0) if prof else 0,
                following_count=getattr(prof, "following_count", 0) if prof else 0,
                folder_rel_path=folder_rel, library_root=config.library_path,
                raw_profile=getattr(prof, "raw_profile", None) if prof else None,
            ),
        )
        return nickname, subpath, folder_rel

    async def _run_api(self) -> None:
        self._api_active = True
        api = self.api_client
        try:
            self.active_label = f"创作者: {self.sec_user_id[:16]}..."
            if self.flush_pending_first:
                self.skip_aweme_ids = await flush_pending_unfavorites(
                    None, uid=config.auth_uid,  # type: ignore[arg-type]
                    uncollect_fn=lambda _t, aid, aweme_type=0, uid="": api.uncollect_aweme(aid, aweme_type=aweme_type, uid=uid),  # type: ignore[union-attr]
                )
                await flush_pending_moves(
                    None,  # type: ignore[arg-type]
                    move_fn=lambda _t, aid, to_collects_id, to_collects_name, from_collects_id="": api.move_aweme_to_collect(  # type: ignore[union-attr]
                        aid, to_collects_id=to_collects_id, to_collects_name=to_collects_name, from_collects_id=from_collects_id,
                    ),
                )
            p_status, p_body, _p_err = await api.get_other_profile(self.sec_user_id)  # type: ignore[union-attr]
            prof = parse_other_profile(p_body) if (p_status == 200 and p_body is not None) else None
            nickname, subpath, folder_rel = self._prepare_creator_profile(prof)

            max_cursor, seen_ids, seen_cursors, page_idx, consecutive_existing = 0, set(), set(), 0, 0
            stop_batches = max(1, int(getattr(config, "update_stop_batches", 2)))
            is_update = config.run_mode == config.MODE_UPDATE
            vq = getattr(config, "video_quality", "orig")
            allow_downgrade = bool(getattr(config, "allow_quality_downgrade", True))
            while True:
                await self.wait_queue_backpressure()
                seen_cursors.add(max_cursor)
                page_idx += 1
                self.current_page_num = page_idx
                status, body, err = await api.get_aweme_post_page(self.sec_user_id, max_cursor=max_cursor, count=18)  # type: ignore[union-attr]
                if status != 200 or body is None:
                    logger.warning(self.name, "post", f"创作者 [{nickname}] 第 {page_idx} 页失败 (HTTP {status}, {err})")
                    break
                page = parse_aweme_list_response(body, video_quality=vq, allow_quality_downgrade=allow_downgrade)
                if not page.ok:
                    logger.warning(self.name, "post", f"创作者 [{nickname}] status_code={page.status_code}")
                    break
                fresh = [w for w in page.works if w.aweme_id not in seen_ids]
                seen_ids.update(w.aweme_id for w in fresh)
                if fresh:
                    res = await process_works_batch(
                        self, fresh, creator_handle=self.sec_user_id, creator_display_name=nickname,
                        subpath=subpath, folder_rel_path=folder_rel, library_root=config.library_path,
                        emit_fn=emit, skip_aweme_ids=self.skip_aweme_ids,
                    )
                    if is_update and res["non_top_total"] > 0:
                        if res["non_top_with_new"] == 0:
                            consecutive_existing += 1
                            if consecutive_existing >= stop_batches:
                                logger.info(self.name, "update", f"创作者 [{nickname}] 连续 {consecutive_existing} 页非置顶作品已存在，增量早停")
                                break
                        else:
                            consecutive_existing = 0
                if not page.has_more or (self.max_pages is not None and page_idx >= self.max_pages):
                    break
                next_cursor = int(page.cursor or 0)
                if next_cursor <= 0 or next_cursor in seen_cursors or (max_cursor > 0 and next_cursor >= max_cursor):
                    logger.info(self.name, "post", f"创作者 [{nickname}] 游标未正常递减 ({max_cursor} -> {next_cursor})，结束翻页")
                    break
                max_cursor = next_cursor
        finally:
            self._api_active = False

    async def _run(self) -> None:
        self._start_time = time.monotonic()
        if self._is_api_mode():
            await self._run_api()
            return
        tab = await chrome.get_tab()
        self._tab = tab
        try:
            url = f"https://www.douyin.com/user/{self.sec_user_id}"
            self.active_label = f"创作者: {self.sec_user_id[:16]}..."
            logger.info(self.name, "navigate", f"正在打开创作者主页: {url}")
            await tab.navigate(url, patterns=[RE_AWEME_POST], settle_sec=1.5)

            if self.flush_pending_first:
                self.skip_aweme_ids = await flush_pending_unfavorites(tab, uid=config.auth_uid)
                await flush_pending_moves(tab)

            try:
                await asyncio.wait_for(tab.other_profile_ready.wait(), timeout=6.0)
            except asyncio.TimeoutError:
                pass

            nickname, subpath, folder_rel = self._prepare_creator_profile(tab.other_profile)

            consecutive_existing = 0
            stop_batches = max(1, int(getattr(config, "update_stop_batches", 2)))
            is_update = config.run_mode == config.MODE_UPDATE

            async for fresh, _page in run_listening_loop(
                tab,
                video_quality=getattr(config, "video_quality", "orig"),
                allow_quality_downgrade=bool(getattr(config, "allow_quality_downgrade", True)),
                max_pages=self.max_pages,
                owner=self.name,
                before_next_page=self.wait_queue_backpressure,
            ):
                self.current_page_num += 1
                if not fresh:
                    continue
                res = await process_works_batch(
                    self,
                    fresh,
                    creator_handle=self.sec_user_id,
                    creator_display_name=nickname,
                    subpath=subpath,
                    folder_rel_path=folder_rel,
                    library_root=config.library_path,
                    emit_fn=emit,
                    skip_aweme_ids=self.skip_aweme_ids,
                )
                # 增量早停判定严格跳过置顶作品（is_top == 1）
                if is_update and res["non_top_total"] > 0:
                    if res["non_top_with_new"] == 0:
                        consecutive_existing += 1
                        if consecutive_existing >= stop_batches:
                            logger.info(
                                self.name,
                                "update",
                                f"创作者 [{nickname}] 连续 {consecutive_existing} 页非置顶作品已存在，增量早停",
                            )
                            break
                    else:
                        consecutive_existing = 0
                self._sync_blocked_count()
        finally:
            self._sync_blocked_count()
            self._tab = None
            await chrome.release_tab(tab)
