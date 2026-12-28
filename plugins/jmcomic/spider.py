"""JMComic 收藏夹、作者全量检索去重与本地收藏三阶段编排爬虫 (plugins/jmcomic/spider.py)。

职责：
1. 阶段一：账号个人多收藏夹分组同步与抓取（同步分组列表、跨分类/本地收藏原子迁移、逐本下载或追更）
2. 阶段二：「目标列表」按作者检索全部本子并自动去重择优下载（账号收藏夹已覆盖不建副本）
3. 阶段三：「本地收藏」指定车牌号直下（免登录可用，爬取完成自动从待爬取项中原子删除并通知前端同步）
4. 支持 `--single-creator` 按单个收藏夹（`fav_<fid>`）、`local_favorites`、目标作者名或单个 `album_id` 触发
5. 响应 `stop_event` 实现优雅撤退与临时文件清理
"""

from __future__ import annotations

import asyncio
import os
from typing import Any, Callable

from core.creeper import logger
from core.plugin_sdk import atomic_link_or_copy_tree, get_spider_blacklisted_ids

from .album_downloader import (
    download_single_album,
    find_any_complete_album_state,
    find_local_album_state,
    is_album_blocked_by_trash,
    load_album_clone_payload,
    load_author_local_references,
    load_local_album_replicas,
    load_local_album_states,
    load_trashed_album_rules,
    rewrite_album_payload_for_target,
    scan_existing_pages,
    upgrade_single_to_multi_chapter_dir,
)
from .client_adapter import JmAuthError, JmClientAdapter, JmClientError
from .config import (
    DEFAULT_FAV_DIR_NAME,
    DEFAULT_FAV_FID,
    LOCAL_FAV_DIR_NAME,
    LOCAL_FAV_HANDLE,
    PLUGIN_DIR,
    atomic_remove_album_target,
    atomic_update_plugin_config,
    extract_album_id,
    normalize_album_list,
    normalize_author_list,
    normalize_string_id_list,
    redact_secrets,
    resolve_jmcomic_library_path,
)
from .dedup import DedupPolicy, enrich_missing_tags_for_dedup
from .fav_sync import (
    build_author_profile_payload,
    build_fav_profile_payload,
    fav_creator_handle,
    format_author_dir,
    format_fav_dir,
    reconcile_album_folder_moves,
    scan_disk_album_index,
    scan_disk_album_locations,
)
from .image_decoder import JmImageDecoder
from .llm_dedup import LlmDedupError, run_author_dedup_pipeline

_EVENT_EMITTER: Callable[[str, dict[str, Any]], None] | None = None


def set_event_emitter(fn: Callable[[str, dict[str, Any]], None] | None) -> None:
    global _EVENT_EMITTER
    _EVENT_EMITTER = fn


def _default_emit(event_type: str, data: dict[str, Any]) -> None:
    if _EVENT_EMITTER is not None:
        _EVENT_EMITTER(event_type, data)


class JMComicSpider:
    """JMComic 异步主爬虫：编排收藏夹同步、跨目录迁移与指定车牌号抓取。"""

    def __init__(
        self,
        *,
        cfg: dict[str, Any],
        db_path: str,
        plugin_dir: str = PLUGIN_DIR,
        mode: str = "update",
        single_creator: str | None = None,
        max_pages: int | None = None,
        stop_event: asyncio.Event | None = None,
        adapter: JmClientAdapter | None = None,
        decoder: JmImageDecoder | None = None,
        emit_fn: Callable[[str, dict[str, Any]], None] | None = None,
        llm_client: Any = None,
    ) -> None:
        self.cfg = cfg
        self.db_path = db_path
        self.blacklist_db_path = db_path
        self.plugin_dir = plugin_dir
        self.mode = "traverse" if str(mode or "update").strip().lower() == "traverse" else "update"
        self.single_creator = str(single_creator or "").strip() or None
        self.max_pages = int(max_pages) if (max_pages is not None and int(max_pages) > 0) else None
        self.stop_event = stop_event or asyncio.Event()
        self.emit_fn = emit_fn or _default_emit
        self.llm_client = llm_client

        self.library_path = resolve_jmcomic_library_path(cfg, plugin_dir=plugin_dir)
        os.makedirs(self.library_path, exist_ok=True)

        crawler_cfg = cfg.get("crawler") if isinstance(cfg.get("crawler"), dict) else {}
        img_conc = max(1, min(16, int(crawler_cfg.get("image_concurrency") or 4)))

        self.adapter = adapter or JmClientAdapter(cfg, stop_event=self.stop_event)
        self._owns_decoder = decoder is None
        self.decoder = decoder or JmImageDecoder(max_workers=min(8, max(2, img_conc)))

        self.total_albums: int = 0
        self.completed_albums: int = 0
        self.active_target: str = ""
        self.current_page_num: int = 0
        self.stats: dict[str, int] = {
            "tweets": 0,
            "tags": 0,
            "downloaded": 0,
            "copied": 0,
            "skipped": 0,
            "failed": 0,
            "bytes": 0,
            "stubbed_images": 0,
        }
        self._album_payload_cache: dict[str, dict[str, Any]] = {}
        self._emitted_profiles: set[str] = set()

    def close(self) -> None:
        if self._owns_decoder:
            self.decoder.close()

    def _emit_profile_once(self, handle: str, payload: dict[str, Any]) -> None:
        clean = str(handle or "").strip()
        if not clean or clean in self._emitted_profiles:
            return
        self.emit_fn("creator_profile", payload)
        self._emitted_profiles.add(clean)

    def _cache_completed_payload(
        self,
        aid: str,
        *,
        src_dir: str,
        src_album_dir: str,
        payload: dict[str, Any],
        fresh_in_run: bool = True,
    ) -> None:
        if not aid or not src_dir or not src_album_dir or not isinstance(payload, dict):
            return
        self._album_payload_cache[aid] = {
            "src_dir": src_dir,
            "src_album_dir": src_album_dir,
            "payload": payload,
            "fresh_in_run": bool(fresh_in_run),
        }

    def _register_replica_state(
        self,
        *,
        aid: str,
        fav_dir: str,
        album_dir_name: str,
        handle: str,
        group_type: str,
        fid: str,
        fav_name: str,
        payload: dict[str, Any] | None,
        local_replicas: dict[str, list[dict[str, Any]]],
        local_states: dict[str, dict[str, Any]],
        disk_locations: dict[str, list[tuple[str, str]]],
        disk_index: dict[str, tuple[str, str]],
    ) -> None:
        if not aid or not fav_dir or not album_dir_name:
            return
        locs = disk_locations.setdefault(aid, [])
        if (fav_dir, album_dir_name) not in locs:
            locs.append((fav_dir, album_dir_name))
        if aid not in disk_index or (group_type != "author" and disk_index[aid][0] == LOCAL_FAV_DIR_NAME):
            disk_index[aid] = (fav_dir, album_dir_name)

        if not isinstance(payload, dict):
            return
        meta = payload.get("extra_metadata") if isinstance(payload.get("extra_metadata"), dict) else {}
        media_files = payload.get("media_files") if isinstance(payload.get("media_files"), list) else []
        chapters = meta.get("chapters") if isinstance(meta.get("chapters"), list) else []
        state = {
            "album_id": aid,
            "handle": handle,
            "group_type": group_type,
            "fid": fid,
            "fav_name": fav_name,
            "fav_dir": fav_dir,
            "album_dir_name": album_dir_name,
            "media_count": len(media_files),
            "total_pages": int(meta.get("total_pages") or len(media_files) or 0),
            "episode_count": int(meta.get("episode_count") or (len(chapters) if chapters else 1)),
            "update_date": str(meta.get("update_date") or "").strip(),
            "download_completed": bool(meta.get("download_completed")),
            "chapters": list(chapters),
        }
        norm_dir = os.path.normcase(fav_dir)
        entries = local_replicas.setdefault(aid, [])
        replaced = False
        for idx, existing in enumerate(entries):
            if os.path.normcase(str(existing.get("fav_dir") or "")) == norm_dir:
                entries[idx] = state
                replaced = True
                break
        if not replaced:
            entries.append(state)
        if aid not in local_states or group_type != "author":
            local_states[aid] = state

    def _find_disk_album_dir(
        self,
        aid: str,
        target_dir: str,
        disk_locations: dict[str, list[tuple[str, str]]],
    ) -> str:
        norm_target = os.path.normcase(target_dir)
        for loc_dir, loc_album_dir in disk_locations.get(aid) or []:
            if os.path.normcase(loc_dir) == norm_target:
                return loc_album_dir
        return ""

    def _prelink_existing_replica_files(
        self,
        *,
        aid: str,
        target_dir: str,
        local_replicas: dict[str, list[dict[str, Any]]],
        disk_locations: dict[str, list[tuple[str, str]]],
    ) -> None:
        """联网追更/补下载前，将另一侧已有目录树预硬链接至目标侧，避免旧页面重复下载。"""
        norm_target = os.path.normcase(target_dir)
        src_dir = ""
        src_album_dir = ""
        src_first_ch = ""

        cached = self._album_payload_cache.get(aid)
        if cached and os.path.normcase(str(cached.get("src_dir") or "")) != norm_target:
            src_dir = str(cached.get("src_dir") or "")
            src_album_dir = str(cached.get("src_album_dir") or "")
            c_meta = (cached.get("payload") or {}).get("extra_metadata") or {}
            c_chs = c_meta.get("chapters") if isinstance(c_meta.get("chapters"), list) else []
            if c_chs and isinstance(c_chs[0], dict):
                src_first_ch = str(c_chs[0].get("dir_name") or "").strip()

        if not src_dir or not src_album_dir:
            src_st = find_any_complete_album_state(local_replicas, aid, exclude_dir=target_dir)
            if src_st and src_st.get("fav_dir") and src_st.get("album_dir_name"):
                src_dir = str(src_st["fav_dir"])
                src_album_dir = str(src_st["album_dir_name"])
                chs = src_st.get("chapters") if isinstance(src_st.get("chapters"), list) else []
                if chs and isinstance(chs[0], dict):
                    src_first_ch = str(chs[0].get("dir_name") or "").strip()

        if not src_dir or not src_album_dir:
            for loc_dir, loc_album_dir in disk_locations.get(aid) or []:
                if os.path.normcase(loc_dir) != norm_target:
                    src_dir, src_album_dir = loc_dir, loc_album_dir
                    break

        if not src_dir or not src_album_dir:
            return
        src_abs = os.path.join(self.library_path, src_dir, src_album_dir)
        if not os.path.isdir(src_abs):
            return

        dst_album_dir = self._find_disk_album_dir(aid, target_dir, disk_locations) or src_album_dir
        dst_abs = os.path.join(self.library_path, target_dir, dst_album_dir)
        if src_first_ch and os.path.isdir(dst_abs):
            upgrade_single_to_multi_chapter_dir(dst_abs, src_first_ch)
        try:
            res = atomic_link_or_copy_tree(src_abs, dst_abs)
            if res.get("linked_or_copied", 0) > 0:
                self.stats["copied"] += int(res["linked_or_copied"])
                locs = disk_locations.setdefault(aid, [])
                if (target_dir, dst_album_dir) not in locs:
                    locs.append((target_dir, dst_album_dir))
        except Exception as exc:
            logger.warning("JMComic", "hardlink", f"本子 #{aid} 预硬链接 {src_dir} -> {target_dir} 失败: {exc}")

    def _project_album_from_source(
        self,
        *,
        aid: str,
        src_dir: str,
        src_album_dir: str,
        base_payload: dict[str, Any],
        target_dir: str,
        target_handle: str,
        target_display_name: str,
        target_group_type: str,
        fid: str,
        fav_name: str,
        is_local: bool,
        ensure_profile_fn: Callable[[], None],
        local_replicas: dict[str, list[dict[str, Any]]],
        local_states: dict[str, dict[str, Any]],
        disk_locations: dict[str, list[tuple[str, str]]],
        disk_index: dict[str, tuple[str, str]],
    ) -> bool:
        """执行同构升级 + `atomic_link_or_copy_tree` 零流量硬链接投影，并在发射 `works_batch` 前保证已发射 `creator_profile`。"""
        src_abs = os.path.join(self.library_path, src_dir, src_album_dir)
        if not os.path.isdir(src_abs):
            return False

        media_list = base_payload.get("media_files") if isinstance(base_payload.get("media_files"), list) else []
        if not media_list:
            return False

        dst_album_dir = self._find_disk_album_dir(aid, target_dir, disk_locations) or src_album_dir
        dst_abs = os.path.join(self.library_path, target_dir, dst_album_dir)

        meta = base_payload.get("extra_metadata") if isinstance(base_payload.get("extra_metadata"), dict) else {}
        chapters = meta.get("chapters") if isinstance(meta.get("chapters"), list) else []
        if chapters and isinstance(chapters[0], dict):
            first_ch_dir = str(chapters[0].get("dir_name") or "").strip()
            if first_ch_dir and os.path.isdir(dst_abs):
                upgrade_single_to_multi_chapter_dir(dst_abs, first_ch_dir)

        try:
            link_res = atomic_link_or_copy_tree(src_abs, dst_abs)
        except Exception as exc:
            logger.warning("JMComic", "hardlink", f"本子 #{aid} 硬链接投影 {src_dir} -> {target_dir} 失败: {exc}")
            return False

        if not os.path.isdir(dst_abs):
            return False

        ensure_profile_fn()
        projected_payload = rewrite_album_payload_for_target(
            base_payload,
            src_dir=src_dir,
            src_album_dir=src_album_dir,
            target_dir=target_dir,
            target_album_dir=dst_album_dir,
            target_handle=target_handle,
            target_display_name=target_display_name,
            target_group_type=target_group_type,
            library_path=self.library_path,
            fid=fid,
            fav_name=fav_name,
            is_local=is_local,
        )
        self.emit_fn("works_batch", {"items": [projected_payload]})
        self.stats["copied"] += int(link_res.get("linked_or_copied") or 0)
        self.stats["skipped"] += int(link_res.get("skipped") or 0)

        self._register_replica_state(
            aid=aid,
            fav_dir=target_dir,
            album_dir_name=dst_album_dir,
            handle=target_handle,
            group_type=target_group_type,
            fid=fid,
            fav_name=fav_name,
            payload=projected_payload,
            local_replicas=local_replicas,
            local_states=local_states,
            disk_locations=disk_locations,
            disk_index=disk_index,
        )
        logger.info(
            "JMComic",
            "hardlink",
            f"[HARDLINK] 本子 #{aid} 零流量硬链接投影: {src_dir} -> {target_dir} "
            f"(链接 {link_res.get('linked_or_copied', 0)} / 复用 {link_res.get('skipped', 0)})",
        )
        return True

    def _try_zero_traffic_project(
        self,
        *,
        aid: str,
        target_dir: str,
        target_handle: str,
        target_display_name: str,
        target_group_type: str,
        fid: str,
        fav_name: str,
        is_local: bool,
        item_meta: dict[str, Any] | None,
        ensure_profile_fn: Callable[[], None],
        local_replicas: dict[str, list[dict[str, Any]]],
        local_states: dict[str, dict[str, Any]],
        disk_locations: dict[str, list[tuple[str, str]]],
        disk_index: dict[str, tuple[str, str]],
    ) -> bool:
        """满足免联网判定（单话完整且无连载新话，或本轮刚完整追更落盘）时执行零流量硬链接投影。"""
        norm_target = os.path.normcase(target_dir)

        # 1. 优先命中本轮进程内存缓存（防异步入库竞态，本轮刚完整下载/追更的本子含多话均可直接投影）
        cached = self._album_payload_cache.get(aid)
        if cached and os.path.normcase(str(cached.get("src_dir") or "")) != norm_target:
            c_payload = cached.get("payload")
            c_meta = c_payload.get("extra_metadata") if isinstance(c_payload, dict) and isinstance(c_payload.get("extra_metadata"), dict) else {}
            if bool(cached.get("fresh_in_run")) and bool(c_meta.get("download_completed")):
                if self._project_album_from_source(
                    aid=aid,
                    src_dir=str(cached["src_dir"]),
                    src_album_dir=str(cached["src_album_dir"]),
                    base_payload=c_payload,
                    target_dir=target_dir,
                    target_handle=target_handle,
                    target_display_name=target_display_name,
                    target_group_type=target_group_type,
                    fid=fid,
                    fav_name=fav_name,
                    is_local=is_local,
                    ensure_profile_fn=ensure_profile_fn,
                    local_replicas=local_replicas,
                    local_states=local_states,
                    disk_locations=disk_locations,
                    disk_index=disk_index,
                ):
                    return True

        # 2. 检查 DB 已有其他侧副本：严格复用 `_can_fast_skip_single_chapter` 判定（多话连载绝不跳过远端追更）
        for src_st in local_replicas.get(aid) or []:
            src_dir = str(src_st.get("fav_dir") or "").strip()
            src_album_dir = str(src_st.get("album_dir_name") or "").strip()
            if not src_dir or not src_album_dir or os.path.normcase(src_dir) == norm_target:
                continue
            if not self._can_fast_skip_single_chapter(aid, src_dir, src_st, item_meta):
                continue
            base_payload = None
            if cached and os.path.normcase(str(cached.get("src_dir") or "")) == os.path.normcase(src_dir):
                base_payload = cached.get("payload")
            if base_payload is None:
                base_payload = load_album_clone_payload(self.db_path, aid, src_dir)
            if base_payload is None:
                continue
            if self._project_album_from_source(
                aid=aid,
                src_dir=src_dir,
                src_album_dir=src_album_dir,
                base_payload=base_payload,
                target_dir=target_dir,
                target_handle=target_handle,
                target_display_name=target_display_name,
                target_group_type=target_group_type,
                fid=fid,
                fav_name=fav_name,
                is_local=is_local,
                ensure_profile_fn=ensure_profile_fn,
                local_replicas=local_replicas,
                local_states=local_states,
                disk_locations=disk_locations,
                disk_index=disk_index,
            ):
                return True

        return False

    def _can_fast_skip_single_chapter(
        self,
        album_id: str,
        fav_dir: str,
        local_state: dict[str, Any] | None,
        fav_item_meta: dict[str, Any] | None,
    ) -> bool:
        """增量模式下，已完整落盘的单话本子且远端未提示新连载章节时直接跳过详情请求。"""
        if self.mode != "update" or not isinstance(local_state, dict):
            return False
        if not bool(local_state.get("download_completed")):
            return False
        if int(local_state.get("episode_count") or 1) >= 2:
            # 多话连载本子需请求 album_detail 检查是否有新增话数
            return False
        if isinstance(fav_item_meta, dict):
            latest_ep = str(fav_item_meta.get("latest_ep") or "").strip()
            latest_ep_aid = str(fav_item_meta.get("latest_ep_aid") or "").strip()
            if latest_ep_aid and latest_ep_aid != album_id:
                return False
            if latest_ep and latest_ep not in ("1", "0"):
                return False

        album_dir_name = str(local_state.get("album_dir_name") or "").strip()
        if not album_dir_name:
            return False
        abs_dir = os.path.join(self.library_path, fav_dir, album_dir_name)
        if not os.path.isdir(abs_dir):
            return False
        existing_pages, has_temp = scan_existing_pages(abs_dir)
        expected = int(local_state.get("total_pages") or 0)
        return (not has_temp) and expected > 0 and len(existing_pages) >= expected

    async def _fetch_folder_albums(
        self,
        *,
        fid: str,
        fav_name: str,
    ) -> list[tuple[str, dict[str, Any]]]:
        """翻页拉取单个收藏夹分组下的全部 `(album_id, item_meta)`，带空页/重复页游标防护。"""
        collected: list[tuple[str, dict[str, Any]]] = []
        seen_ids: set[str] = set()
        page_num = 1

        while not self.stop_event.is_set():
            if self.max_pages is not None and page_num > self.max_pages:
                break
            self.active_target = f"收藏夹:{fav_name}"
            self.current_page_num = page_num

            if page_num > 1:
                await self.adapter.pace_api()

            try:
                fav_page = await self.adapter.get_favorite_page(folder_id=fid, page=page_num)
            except JmClientError as exc:
                logger.warning(
                    "JMComic",
                    "favorites",
                    f"拉取收藏夹「{fav_name}」(FID={fid}) 第 {page_num} 页失败: {redact_secrets(exc, self.cfg)}",
                )
                break

            content = list(getattr(fav_page, "content", None) or [])
            if not content:
                break

            added_in_page = 0
            for raw_aid, raw_info in content:
                aid = extract_album_id(str(raw_aid))
                if not aid or aid in seen_ids:
                    continue
                seen_ids.add(aid)
                info = dict(raw_info) if isinstance(raw_info, dict) else {}
                collected.append((aid, info))
                added_in_page += 1

            # 防御远端返回重复页导致的死循环
            if added_in_page == 0:
                break

            try:
                page_count = int(getattr(fav_page, "page_count", 0) or 0)
            except Exception:
                page_count = 0
            if page_count > 0 and page_num >= page_count:
                break
            page_num += 1

        return collected

    async def _run_favorites_phase(
        self,
        *,
        target_fid: str | None,
        local_states: dict[str, dict[str, Any]],
        disk_index: dict[str, tuple[str, str]],
        local_replicas: dict[str, list[dict[str, Any]]] | None = None,
        disk_locations: dict[str, list[tuple[str, str]]] | None = None,
        trashed_rules: dict[str, list[dict[str, str]]] | None = None,
        author_dirs: set[str] | None = None,
    ) -> set[str]:
        """阶段一：同步账号收藏夹分组、原子迁移改分类/本地收藏目录并抓取已启用分组。"""
        covered_album_ids: set[str] = set()
        if local_replicas is None:
            local_replicas = load_local_album_replicas(self.db_path)
        if disk_locations is None:
            disk_locations = scan_disk_album_locations(self.library_path)
        if trashed_rules is None:
            trashed_rules = load_trashed_album_rules(self.db_path)

        if not self.adapter.has_credentials():
            msg = "未配置 JMComic 账号密码或 Cookie，跳过账号收藏夹抓取"
            if target_fid is not None:
                logger.error("JMComic", "auth", msg)
                self.emit_fn(
                    "auth_error",
                    {"kind": "credentials", "reason": "missing_credentials", "message": msg},
                )
            else:
                logger.info("JMComic", "auth", msg)
            return covered_album_ids

        try:
            await self.adapter.ensure_logged_in()
            collects = await self.adapter.list_favorite_folders(fetch_custom_totals=True)
        except JmAuthError as exc:
            err_msg = f"JMComic 账号登录失败（已中止收藏夹阶段）: {redact_secrets(exc, self.cfg)}"
            logger.error("JMComic", "auth", err_msg)
            self.emit_fn(
                "auth_error",
                {"kind": "credentials", "reason": "auth_failed", "message": err_msg},
            )
            return covered_album_ids
        except JmClientError as exc:
            logger.error("JMComic", "favorites", f"同步 JMComic 收藏夹分组失败: {redact_secrets(exc, self.cfg)}")
            return covered_album_ids

        account_name = self.adapter.account_name or str((self.cfg.get("auth") or {}).get("username") or "").strip()
        account_status = f"已登录 {account_name}" if account_name else "已登录"
        try:
            atomic_update_plugin_config(
                self.plugin_dir,
                {
                    "crawler": {"known_collects": collects},
                    "auth": {
                        "account_status": account_status,
                        "account_name": account_name,
                    },
                },
            )
            self.emit_fn(
                "collects_synced",
                {
                    "count": len(collects),
                    "status_text": f"已同步 {len(collects)} 个 JMComic 收藏夹分组",
                },
            )
        except Exception as exc:
            logger.warning("JMComic", "favorites", f"保存收藏夹分组快照失败: {exc}")

        crawler_cfg = self.cfg.get("crawler") if isinstance(self.cfg.get("crawler"), dict) else {}
        disabled_ids = set(normalize_string_id_list(crawler_cfg.get("disabled_collects_ids")))
        known_fav_dirs: set[str] = {LOCAL_FAV_DIR_NAME, DEFAULT_FAV_DIR_NAME}
        for c in collects:
            cfid = str(c.get("id") or DEFAULT_FAV_FID).strip()
            cname = str(c.get("name") or "").strip() or (
                DEFAULT_FAV_DIR_NAME if cfid == DEFAULT_FAV_FID else f"收藏夹_{cfid}"
            )
            known_fav_dirs.add(format_fav_dir(cname, cfid, is_local=False))

        # 先处理自定义分组，最后处理默认收藏夹 FID="0"（避免同一本子落入两个目录）
        custom_folders = [c for c in collects if str(c.get("id")) != DEFAULT_FAV_FID]
        default_folders = [c for c in collects if str(c.get("id")) == DEFAULT_FAV_FID]
        ordered_folders = custom_folders + default_folders

        if target_fid is not None:
            ordered_folders = [c for c in ordered_folders if str(c.get("id")) == target_fid]
            if not ordered_folders:
                fallback_name = DEFAULT_FAV_DIR_NAME if target_fid == DEFAULT_FAV_FID else f"收藏夹_{target_fid}"
                ordered_folders = [{"id": target_fid, "name": fallback_name}]
        else:
            ordered_folders = [c for c in ordered_folders if str(c.get("id")) not in disabled_ids]

        if not ordered_folders:
            logger.info("JMComic", "favorites", "没有启用的账号收藏夹分组，跳过收藏夹阶段")
            return covered_album_ids

        fav_target_map: dict[str, tuple[str, str, str]] = {}
        download_queue: list[tuple[str, str, str, str, dict[str, Any]]] = []
        custom_claimed_ids: set[str] = set()

        for folder in ordered_folders:
            if self.stop_event.is_set():
                raise asyncio.CancelledError("收到 STOP 信号")
            fid = str(folder.get("id") or DEFAULT_FAV_FID).strip()
            fname = str(folder.get("name") or "").strip() or (
                DEFAULT_FAV_DIR_NAME if fid == DEFAULT_FAV_FID else f"收藏夹_{fid}"
            )
            fdir = format_fav_dir(fname, fid, is_local=False)
            known_fav_dirs.add(fdir)
            fhandle = fav_creator_handle(fid, is_local=False)

            self._emit_profile_once(
                fhandle,
                build_fav_profile_payload(
                    fid=fid,
                    fav_name=fname,
                    fav_dir=fdir,
                    library_path=self.library_path,
                    is_local=False,
                ),
            )

            items = await self._fetch_folder_albums(fid=fid, fav_name=fname)
            for aid, item_meta in items:
                if fid == DEFAULT_FAV_FID and aid in custom_claimed_ids:
                    continue
                if aid in covered_album_ids:
                    continue
                covered_album_ids.add(aid)
                if fid != DEFAULT_FAV_FID:
                    custom_claimed_ids.add(aid)
                fav_target_map[aid] = (fid, fname, fdir)
                download_queue.append((aid, fid, fname, fdir, item_meta))

        if fav_target_map:
            moved = reconcile_album_folder_moves(
                self.db_path,
                self.library_path,
                fav_target_map,
                emit_fn=self.emit_fn,
                known_fav_dirs=known_fav_dirs,
                author_dirs=author_dirs,
            )
            if moved > 0:
                # 迁移后刷新本地状态与磁盘索引，确保后续下载定位到新目录
                local_states.clear()
                local_states.update(load_local_album_states(self.db_path))
                local_replicas.clear()
                local_replicas.update(load_local_album_replicas(self.db_path))
                disk_index.clear()
                disk_index.update(scan_disk_album_index(self.library_path))
                disk_locations.clear()
                disk_locations.update(scan_disk_album_locations(self.library_path))

        blacklisted = get_spider_blacklisted_ids(
            self, db_path=self.db_path, source="jmcomic", include_trashed=False
        )
        self.total_albums += len(download_queue)

        for aid, fid, fname, fdir, item_meta in download_queue:
            if self.stop_event.is_set():
                raise asyncio.CancelledError("收到 STOP 信号")
            fhandle = fav_creator_handle(fid, is_local=False)
            if aid in blacklisted or is_album_blocked_by_trash(
                trashed_rules, aid, target_dir=fdir, target_handle=fhandle, target_group_type="favorites"
            ):
                self.completed_albums += 1
                continue

            st = find_local_album_state(local_replicas, aid, fdir)
            if self._can_fast_skip_single_chapter(aid, fdir, st, item_meta):
                skipped_cnt = int((st or {}).get("total_pages") or 0)
                self.stats["skipped"] += skipped_cnt
                self.completed_albums += 1
                continue

            def _ensure_fav_profile(_fid: str = fid, _fname: str = fname, _fdir: str = fdir, _fh: str = fhandle) -> None:
                self._emit_profile_once(
                    _fh,
                    build_fav_profile_payload(
                        fid=_fid,
                        fav_name=_fname,
                        fav_dir=_fdir,
                        library_path=self.library_path,
                        is_local=False,
                    ),
                )

            if self._try_zero_traffic_project(
                aid=aid,
                target_dir=fdir,
                target_handle=fhandle,
                target_display_name=fname,
                target_group_type="favorites",
                fid=fid,
                fav_name=fname,
                is_local=False,
                item_meta=item_meta,
                ensure_profile_fn=_ensure_fav_profile,
                local_replicas=local_replicas,
                local_states=local_states,
                disk_locations=disk_locations,
                disk_index=disk_index,
            ):
                self.completed_albums += 1
                continue

            self._prelink_existing_replica_files(
                aid=aid,
                target_dir=fdir,
                local_replicas=local_replicas,
                disk_locations=disk_locations,
            )

            await self.adapter.pace_api()
            res = await download_single_album(
                spider=self,
                adapter=self.adapter,
                decoder=self.decoder,
                album_id=aid,
                fid=fid,
                fav_name=fname,
                fav_dir=fdir,
                is_local=False,
                local_state=st,
                disk_index=disk_index,
                disk_locations=disk_locations,
                mode=self.mode,
                stop_event=self.stop_event,
                emit_fn=self.emit_fn,
                creator_handle=fhandle,
                creator_display_name=fname,
                creator_group_type="favorites",
            )
            if isinstance(res.get("payload"), dict):
                if bool(res.get("completed")):
                    self._cache_completed_payload(
                        aid,
                        src_dir=fdir,
                        src_album_dir=str(res.get("album_dir_name") or ""),
                        payload=res["payload"],
                        fresh_in_run=True,
                    )
                self._register_replica_state(
                    aid=aid,
                    fav_dir=fdir,
                    album_dir_name=str(res.get("album_dir_name") or ""),
                    handle=fhandle,
                    group_type="favorites",
                    fid=fid,
                    fav_name=fname,
                    payload=res["payload"],
                    local_replicas=local_replicas,
                    local_states=local_states,
                    disk_locations=disk_locations,
                    disk_index=disk_index,
                )
            self.completed_albums += 1

        return covered_album_ids

    async def _fetch_author_albums(self, author_name: str) -> list[tuple[str, dict[str, Any]]]:
        """翻页检索单个作者的全部 `(album_id, item_meta)`，带单本重定向与重复页熔断保护。"""
        collected: list[tuple[str, dict[str, Any]]] = []
        seen_ids: set[str] = set()
        page_num = 1

        while not self.stop_event.is_set():
            if self.max_pages is not None and page_num > self.max_pages:
                break
            self.active_target = f"作者:{author_name}"
            self.current_page_num = page_num

            if page_num > 1:
                await self.adapter.pace_api()

            try:
                search_page = await self.adapter.search_author(author_name, page=page_num)
            except JmClientError as exc:
                logger.warning(
                    "JMComic",
                    "author",
                    f"检索作者「{author_name}」第 {page_num} 页失败: {redact_secrets(exc, self.cfg)}",
                )
                break

            content = list(getattr(search_page, "content", None) or [])
            if not content and bool(getattr(search_page, "is_single_album", False)):
                single_album = getattr(search_page, "single_album", None)
                if single_album is not None:
                    aid_single = extract_album_id(str(getattr(single_album, "album_id", "") or getattr(single_album, "id", "")))
                    if aid_single:
                        content = [
                            (
                                aid_single,
                                {
                                    "name": str(getattr(single_album, "name", "") or getattr(single_album, "title", "")),
                                    "author": list(getattr(single_album, "authors", None) or []),
                                    "tags": list(getattr(single_album, "tags", None) or []),
                                },
                            )
                        ]

            if not content:
                break

            added_in_page = 0
            for raw_aid, raw_info in content:
                aid = extract_album_id(str(raw_aid))
                if not aid or aid in seen_ids:
                    continue
                seen_ids.add(aid)
                info = dict(raw_info) if isinstance(raw_info, dict) else {}
                collected.append((aid, info))
                added_in_page += 1

            if added_in_page == 0:
                break

            if bool(getattr(search_page, "is_single_album", False)):
                break

            try:
                page_count = int(getattr(search_page, "page_count", 0) or 0)
            except Exception:
                page_count = 0
            if page_count > 0 and page_num >= page_count:
                break
            page_num += 1

        return collected

    async def _run_author_targets_phase(
        self,
        *,
        target_authors: list[str],
        covered_by_favorites: set[str],
        local_states: dict[str, dict[str, Any]],
        disk_index: dict[str, tuple[str, str]],
        local_replicas: dict[str, list[dict[str, Any]]] | None = None,
        disk_locations: dict[str, list[tuple[str, str]]] | None = None,
        trashed_rules: dict[str, list[dict[str, str]]] | None = None,
    ) -> set[str]:
        """阶段二：按「目标列表」作者检索全量作品并自动去重择优下载（与账号收藏夹双目录硬链接共存）。"""
        covered_by_authors: set[str] = set()
        if not target_authors:
            return covered_by_authors
        if local_replicas is None:
            local_replicas = load_local_album_replicas(self.db_path)
        if disk_locations is None:
            disk_locations = scan_disk_album_locations(self.library_path)
        if trashed_rules is None:
            trashed_rules = load_trashed_album_rules(self.db_path)

        policy = DedupPolicy.from_config(self.cfg)
        blacklisted = get_spider_blacklisted_ids(
            self, db_path=self.db_path, source="jmcomic", include_trashed=False
        )
        owned_ids: set[str] = set(local_states.keys()) | set(disk_index.keys()) | set(covered_by_favorites)

        for author_name in target_authors:
            if self.stop_event.is_set():
                raise asyncio.CancelledError("收到 STOP 信号")

            raw_items = await self._fetch_author_albums(author_name)
            if not raw_items:
                logger.info("JMComic", "author", f"作者「{author_name}」未检索到任何本子")
                continue

            raw_items, html_tag_count = await enrich_missing_tags_for_dedup(
                raw_items,
                adapter=self.adapter,
                target_author=author_name,
                policy=policy,
                max_pages=self.max_pages or 20,
                stop_event=self.stop_event,
            )
            if html_tag_count:
                logger.info(
                    "JMComic",
                    "dedup",
                    f"作者「{author_name}」已通过 HTML 搜索页批量补齐 {html_tag_count} 部作品标签",
                )

            local_refs: list[dict[str, Any]] = []
            if policy.enabled and policy.llm_enabled:
                raw_ids = {aid for aid, _ in raw_items}
                local_refs = await asyncio.to_thread(
                    load_author_local_references,
                    self.db_path,
                    author_name,
                    exclude_album_ids=raw_ids,
                )

            cache_path = os.path.join(self.plugin_dir, "data", "llm_dedup_cache.json")
            try:
                decision = await run_author_dedup_pipeline(
                    raw_items,
                    target_author=author_name,
                    policy=policy,
                    cfg=self.cfg,
                    owned_album_ids=owned_ids,
                    local_references=local_refs,
                    llm_client=self.llm_client,
                    cache_path=cache_path,
                )
            except LlmDedupError as exc:
                logger.error(
                    "JMComic",
                    "dedup",
                    f"作者「{author_name}」LLM 去重失败，按严格保护策略跳过本轮下载：{redact_secrets(str(exc), self.cfg)}",
                )
                continue

            custom_cnt = sum(1 for d in decision.llm_dropped if d.get("drop_type") == "custom_exclusion")
            llm_summary = ""
            if decision.llm_invoked:
                llm_meta_parts: list[str] = []
                if custom_cnt:
                    llm_meta_parts.append(f"含自定义排除 {custom_cnt} 部")
                llm_meta_parts.append("命中缓存" if decision.cache_hit else "实时推理")
                llm_summary = f"，LLM 去重 {len(decision.llm_dropped)} 部（{'，'.join(llm_meta_parts)}）"

            logger.info(
                "JMComic",
                "author",
                f"作者「{author_name}」检索 {len(raw_items)} 部"
                f"（过滤非目标作者 {decision.filtered_by_author} 部，"
                f"规则去重 {len(decision.rule_dropped)} 部{llm_summary}，"
                f"待处理 {len(decision.selected)} 部）",
            )
            for d in decision.rule_dropped:
                logger.info(
                    "JMComic",
                    "dedup",
                    f"[规则去重] 跳过 #{d['dropped_id']}「{d['dropped_title']}」"
                    f" → 保留 #{d['kept_id']}「{d['kept_title']}」",
                )
            for d in decision.llm_dropped:
                if d.get("drop_type") == "custom_exclusion":
                    logger.info(
                        "JMComic",
                        "dedup",
                        f"[LLM自定义排除] 跳过 #{d['dropped_id']}「{d['dropped_title']}」｜理由：{d['reason']}",
                    )
                else:
                    local_tag = "（本地库已有）" if d.get("kept_is_local_only") else ""
                    logger.info(
                        "JMComic",
                        "dedup",
                        f"[LLM去重] 跳过 #{d['dropped_id']}「{d['dropped_title']}」"
                        f" → 保留 #{d['kept_id']}「{d['kept_title']}」{local_tag}｜理由：{d['reason']}",
                    )

            if not decision.selected:
                continue

            author_dir = format_author_dir(author_name)
            self.total_albums += len(decision.selected)

            def _ensure_author_profile(_an: str = author_name, _ad: str = author_dir) -> None:
                self._emit_profile_once(
                    _an,
                    build_author_profile_payload(
                        author_name=_an,
                        author_dir=_ad,
                        library_path=self.library_path,
                    ),
                )

            for aid, item_meta in decision.selected:
                if self.stop_event.is_set():
                    raise asyncio.CancelledError("收到 STOP 信号")
                if aid in blacklisted or is_album_blocked_by_trash(
                    trashed_rules, aid, target_dir=author_dir, target_handle=author_name, target_group_type="author"
                ):
                    self.completed_albums += 1
                    continue

                covered_by_authors.add(aid)
                owned_ids.add(aid)

                st = find_local_album_state(local_replicas, aid, author_dir)
                if self._can_fast_skip_single_chapter(aid, author_dir, st, item_meta):
                    self.stats["skipped"] += int((st or {}).get("total_pages") or 0)
                    self.completed_albums += 1
                    continue

                # 若收藏夹或其他作者目录已有满足免联网条件的完整副本，直接零流量硬链接投影
                if self._try_zero_traffic_project(
                    aid=aid,
                    target_dir=author_dir,
                    target_handle=author_name,
                    target_display_name=author_name,
                    target_group_type="author",
                    fid="",
                    fav_name="",
                    is_local=True,
                    item_meta=item_meta,
                    ensure_profile_fn=_ensure_author_profile,
                    local_replicas=local_replicas,
                    local_states=local_states,
                    disk_locations=disk_locations,
                    disk_index=disk_index,
                ):
                    self.completed_albums += 1
                    continue

                # 多话连载或源侧不完整/缺元数据：先预链接已有副本页避免重复下载，再联网追更/补下载
                _ensure_author_profile()
                self._prelink_existing_replica_files(
                    aid=aid,
                    target_dir=author_dir,
                    local_replicas=local_replicas,
                    disk_locations=disk_locations,
                )

                await self.adapter.pace_api()
                res = await download_single_album(
                    spider=self,
                    adapter=self.adapter,
                    decoder=self.decoder,
                    album_id=aid,
                    fid="",
                    fav_name="",
                    fav_dir=author_dir,
                    is_local=True,
                    local_state=st,
                    disk_index=disk_index,
                    disk_locations=disk_locations,
                    mode=self.mode,
                    stop_event=self.stop_event,
                    emit_fn=self.emit_fn,
                    creator_handle=author_name,
                    creator_display_name=author_name,
                    creator_group_type="author",
                )
                if isinstance(res.get("payload"), dict):
                    if bool(res.get("completed")):
                        self._cache_completed_payload(
                            aid,
                            src_dir=author_dir,
                            src_album_dir=str(res.get("album_dir_name") or ""),
                            payload=res["payload"],
                            fresh_in_run=True,
                        )
                    self._register_replica_state(
                        aid=aid,
                        fav_dir=author_dir,
                        album_dir_name=str(res.get("album_dir_name") or ""),
                        handle=author_name,
                        group_type="author",
                        fid="",
                        fav_name="",
                        payload=res["payload"],
                        local_replicas=local_replicas,
                        local_states=local_states,
                        disk_locations=disk_locations,
                        disk_index=disk_index,
                    )
                self.completed_albums += 1

        return covered_by_authors

    def _consume_local_album_target(self, album_id: str, *, reason: str) -> None:
        """爬取完成或已覆盖后，原子从磁盘最新 `targets.albums` 移除该车牌号并通知前端刷新配置。"""
        aid = extract_album_id(album_id)
        if not aid:
            return
        try:
            removed = atomic_remove_album_target(self.plugin_dir, aid)
        except Exception as exc:
            logger.warning("JMComic", "config", f"从本地收藏待爬取项移除 JM{aid} 失败: {exc}")
            return

        if not removed:
            return

        targets_cfg = self.cfg.get("targets")
        if isinstance(targets_cfg, dict) and isinstance(targets_cfg.get("albums"), list):
            targets_cfg["albums"] = [
                x for x in targets_cfg["albums"] if extract_album_id(str(x)) != aid
            ]

        msg = f"JM{aid} {reason}，已从「本地收藏」待爬取项中删除"
        logger.info("JMComic", "local", msg)
        self.emit_fn(
            "config_updated",
            {
                "album_id": aid,
                "reason": reason,
                "message": msg,
            },
        )

    async def _run_local_targets_phase(
        self,
        *,
        target_albums: list[str],
        covered_by_others: set[str],
        local_states: dict[str, dict[str, Any]],
        disk_index: dict[str, tuple[str, str]],
        local_replicas: dict[str, list[dict[str, Any]]] | None = None,
        disk_locations: dict[str, list[tuple[str, str]]] | None = None,
        trashed_rules: dict[str, list[dict[str, str]]] | None = None,
    ) -> None:
        """阶段三：抓取「本地收藏」待爬取车牌号列表；每本完成后自动从待爬取项中删除。"""
        if not target_albums:
            return
        if local_replicas is None:
            local_replicas = load_local_album_replicas(self.db_path)
        if disk_locations is None:
            disk_locations = scan_disk_album_locations(self.library_path)
        if trashed_rules is None:
            trashed_rules = load_trashed_album_rules(self.db_path)

        blacklisted = get_spider_blacklisted_ids(
            self, db_path=self.db_path, source="jmcomic", include_trashed=False
        )
        self.total_albums += len(target_albums)

        for aid in target_albums:
            if self.stop_event.is_set():
                raise asyncio.CancelledError("收到 STOP 信号")
            if not aid:
                self.completed_albums += 1
                continue
            if aid in covered_by_others:
                self._consume_local_album_target(aid, reason="已由收藏夹或目标作者覆盖")
                self.completed_albums += 1
                continue
            if aid in blacklisted:
                self._consume_local_album_target(aid, reason="已在黑名单中")
                self.completed_albums += 1
                continue

            # 若该本子存在双副本，优先就地更新收藏夹副本并在完成后同步硬链接至伴生作者副本
            replicas_for_aid = list(local_replicas.get(aid) or [])
            fav_replicas = [
                r for r in replicas_for_aid
                if str(r.get("group_type") or "") != "author" and str(r.get("fav_dir") or "").strip()
            ]
            author_replicas = [
                r for r in replicas_for_aid
                if str(r.get("group_type") or "") == "author" and str(r.get("fav_dir") or "").strip()
            ]
            primary_st = fav_replicas[0] if fav_replicas else (author_replicas[0] if author_replicas else local_states.get(aid))

            use_local = True
            eff_fid = ""
            eff_fav_name = LOCAL_FAV_DIR_NAME
            eff_fav_dir = LOCAL_FAV_DIR_NAME
            eff_handle: str = LOCAL_FAV_HANDLE
            eff_group_type = "favorites"

            if isinstance(primary_st, dict) and primary_st.get("handle") and primary_st["handle"] != LOCAL_FAV_HANDLE and primary_st.get("fav_dir"):
                existing_handle = str(primary_st["handle"]).strip()
                existing_gt = str(primary_st.get("group_type") or "").strip().lower()
                use_local = not existing_handle.startswith("fav_")
                eff_fid = str(primary_st.get("fid") or DEFAULT_FAV_FID) if not use_local else ""
                eff_fav_name = str(primary_st.get("fav_name") or primary_st["fav_dir"])
                eff_fav_dir = str(primary_st["fav_dir"])
                eff_handle = existing_handle
                eff_group_type = existing_gt or ("favorites" if not use_local else "author")
            elif aid in disk_index and disk_index[aid][0] != LOCAL_FAV_DIR_NAME:
                eff_fav_dir = disk_index[aid][0]
                eff_fav_name = eff_fav_dir
                use_local = True
                eff_fid = ""
                eff_handle = eff_fav_dir
                eff_group_type = "author"

            if is_album_blocked_by_trash(
                trashed_rules, aid, target_dir=eff_fav_dir, target_handle=eff_handle, target_group_type=eff_group_type
            ):
                self._consume_local_album_target(aid, reason="已在回收站中")
                self.completed_albums += 1
                continue

            if use_local and eff_fav_dir == LOCAL_FAV_DIR_NAME:
                self._emit_profile_once(
                    LOCAL_FAV_HANDLE,
                    build_fav_profile_payload(
                        fid="",
                        fav_name=LOCAL_FAV_DIR_NAME,
                        fav_dir=LOCAL_FAV_DIR_NAME,
                        library_path=self.library_path,
                        is_local=True,
                    ),
                )

            sibling_authors = [
                r for r in author_replicas
                if os.path.normcase(str(r.get("fav_dir") or "")) != os.path.normcase(eff_fav_dir)
            ]

            if self._can_fast_skip_single_chapter(aid, eff_fav_dir, primary_st, None):
                self.stats["skipped"] += int((primary_st or {}).get("total_pages") or 0)
                self._consume_local_album_target(aid, reason="本地已完整存在")
                self.completed_albums += 1
                continue

            await self.adapter.pace_api()
            res = await download_single_album(
                spider=self,
                adapter=self.adapter,
                decoder=self.decoder,
                album_id=aid,
                fid=eff_fid,
                fav_name=eff_fav_name,
                fav_dir=eff_fav_dir,
                is_local=use_local,
                local_state=primary_st,
                disk_index=disk_index,
                disk_locations=disk_locations,
                mode=self.mode,
                stop_event=self.stop_event,
                emit_fn=self.emit_fn,
                creator_handle=eff_handle,
                creator_display_name=eff_fav_name,
                creator_group_type=eff_group_type,
            )
            if isinstance(res.get("payload"), dict):
                self._register_replica_state(
                    aid=aid,
                    fav_dir=eff_fav_dir,
                    album_dir_name=str(res.get("album_dir_name") or ""),
                    handle=eff_handle,
                    group_type=eff_group_type,
                    fid=eff_fid,
                    fav_name=eff_fav_name,
                    payload=res["payload"],
                    local_replicas=local_replicas,
                    local_states=local_states,
                    disk_locations=disk_locations,
                    disk_index=disk_index,
                )
                if bool(res.get("completed")) and sibling_authors:
                    src_album_dir = str(res.get("album_dir_name") or "")
                    for sib in sibling_authors:
                        sib_dir = str(sib.get("fav_dir") or "").strip()
                        sib_handle = str(sib.get("handle") or sib_dir).strip()
                        sib_display = str(sib.get("fav_name") or sib_handle).strip() or sib_handle
                        if not sib_dir:
                            continue
                        self._project_album_from_source(
                            aid=aid,
                            src_dir=eff_fav_dir,
                            src_album_dir=src_album_dir,
                            base_payload=res["payload"],
                            target_dir=sib_dir,
                            target_handle=sib_handle,
                            target_display_name=sib_display,
                            target_group_type="author",
                            fid="",
                            fav_name="",
                            is_local=True,
                            ensure_profile_fn=lambda _h=sib_handle, _d=sib_dir: self._emit_profile_once(
                                _h,
                                build_author_profile_payload(
                                    author_name=_h,
                                    author_dir=_d,
                                    library_path=self.library_path,
                                ),
                            ),
                            local_replicas=local_replicas,
                            local_states=local_states,
                            disk_locations=disk_locations,
                            disk_index=disk_index,
                        )

            if bool(res.get("completed")):
                self._consume_local_album_target(aid, reason="爬取完成")
            self.completed_albums += 1

    async def run(self) -> dict[str, int]:
        """执行完整三阶段抓取任务（或单目标抓取），退出时自动清理资源。"""
        crawler_cfg = self.cfg.get("crawler") if isinstance(self.cfg.get("crawler"), dict) else {}
        targets_cfg = self.cfg.get("targets") if isinstance(self.cfg.get("targets"), dict) else {}

        crawl_favorites = bool(crawler_cfg.get("crawl_favorites", True))
        traverse_skip_fav = bool(crawler_cfg.get("traverse_skip_favorites", False))
        crawl_author_targets = bool(crawler_cfg.get("crawl_author_targets", True))
        crawl_local_targets = bool(crawler_cfg.get("crawl_local_targets", True))
        configured_authors = normalize_author_list(targets_cfg.get("authors"))
        configured_albums = normalize_album_list(targets_cfg.get("albums"))
        configured_author_dirs = {format_author_dir(a) for a in configured_authors if str(a).strip()}

        local_replicas = load_local_album_replicas(self.db_path)
        local_states = load_local_album_states(self.db_path)
        disk_index = scan_disk_album_index(self.library_path)
        disk_locations = scan_disk_album_locations(self.library_path)
        trashed_rules = load_trashed_album_rules(self.db_path)

        run_fav = False
        target_fid: str | None = None
        author_targets_to_run: list[str] = []
        local_targets_to_run: list[str] = []

        if self.single_creator:
            sc = self.single_creator.strip()
            sc_low = sc.lower()
            configured_author_map = {a.lower(): a for a in configured_authors}
            if sc_low == LOCAL_FAV_HANDLE:
                local_targets_to_run = configured_albums
            elif sc_low.startswith("fav_"):
                run_fav = True
                target_fid = sc[4:].strip() or DEFAULT_FAV_FID
            elif sc_low in configured_author_map:
                author_targets_to_run = [configured_author_map[sc_low]]
            else:
                direct_aid = extract_album_id(sc)
                if direct_aid:
                    local_targets_to_run = [direct_aid]
                elif sc:
                    author_targets_to_run = [sc]
                else:
                    logger.warning("JMComic", "schedule", f"无法识别的 --single-creator 目标: {sc}")
                    return dict(self.stats)
        else:
            run_fav = crawl_favorites and not (self.mode == "traverse" and traverse_skip_fav)
            if crawl_author_targets:
                author_targets_to_run = configured_authors
            if crawl_local_targets:
                local_targets_to_run = configured_albums

        covered_ids: set[str] = set()
        try:
            if run_fav:
                covered_ids = await self._run_favorites_phase(
                    target_fid=target_fid,
                    local_states=local_states,
                    disk_index=disk_index,
                    local_replicas=local_replicas,
                    disk_locations=disk_locations,
                    trashed_rules=trashed_rules,
                    author_dirs=configured_author_dirs,
                )

            if author_targets_to_run and not self.stop_event.is_set():
                author_covered = await self._run_author_targets_phase(
                    target_authors=author_targets_to_run,
                    covered_by_favorites=covered_ids,
                    local_states=local_states,
                    disk_index=disk_index,
                    local_replicas=local_replicas,
                    disk_locations=disk_locations,
                    trashed_rules=trashed_rules,
                )
                covered_ids |= author_covered

            if local_targets_to_run and not self.stop_event.is_set():
                await self._run_local_targets_phase(
                    target_albums=local_targets_to_run,
                    covered_by_others=covered_ids,
                    local_states=local_states,
                    disk_index=disk_index,
                    local_replicas=local_replicas,
                    disk_locations=disk_locations,
                    trashed_rules=trashed_rules,
                )
        finally:
            self.close()

        return dict(self.stats)
