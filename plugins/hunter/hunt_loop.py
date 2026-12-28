"""
哈基米会话生命周期与主循环执行器 (plugins/hunter/hunt_loop.py)。
"""

from __future__ import annotations

import asyncio
from collections import Counter
import json
import os
import threading
import time
from typing import Any

import httpx

from core.plugin_sdk import SlidingThroughputMeter, emit_event, load_plugin_config
from plugins.hunter.dedup_index import LibraryDedupIndex
from plugins.hunter.hunt_pipeline import (
    drain_rank_pool,
    emit_hunter_status as _emit_hunter_status_impl,
    fetch_sites_and_filter,
    finalize_hunt_session,
)
from plugins.hunter.promote_service import resolve_hunter_library_root
from plugins.hunter.quality_filter import DEFAULT_QUALITY_EXCLUDE_TAGS
from plugins.hunter.rank_pool import SiteRankPoolManager
from plugins.hunter.session_store import (
    FIXED_PENDING_POOL_LIMIT,
    HunterSessionStore,
    clamp_run_constraints,
)
from plugins.hunter.sources import get_source
from plugins.hunter.wanderer import DEFAULT_UA, BooruWanderer

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(PLUGIN_DIR, "..", ".."))


def _policy_tag_signature(policy: dict[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...], str]:
    pos = tuple(str(t).strip().lower() for t in (policy.get("positive_tags") or []) if str(t).strip())
    neg = tuple(str(t).strip().lower() for t in (policy.get("negative_tags") or []) if str(t).strip())
    lex = json.dumps(policy.get("tag_lexicon") or {}, ensure_ascii=False, sort_keys=True)
    return pos, neg, lex


async def _wait_if_paused(stop_ev: threading.Event, paused_ev: threading.Event) -> bool:
    while paused_ev.is_set() and not stop_ev.is_set():
        await asyncio.sleep(0.25)
    return not stop_ev.is_set()


class HuntSessionRunner:
    """封装单个捕猎会话的运行态、热加载策略、状态广播、待审池流控与主循环编排。"""

    def __init__(
        self,
        *,
        sid: str,
        store: HunterSessionStore,
        sess: dict[str, Any],
        stop_ev: threading.Event,
        paused_ev: threading.Event,
        plugin_dir: str = PLUGIN_DIR,
        project_root: str = PROJECT_ROOT,
    ) -> None:
        self.sid = sid
        self.store = store
        self.stop_ev = stop_ev
        self.paused_ev = paused_ev
        self.plugin_dir = plugin_dir
        self.project_root = project_root

        cfg = load_plugin_config(plugin_dir, project_root=project_root)
        self._plugin_cfg = cfg
        sources_cfg = cfg.get("sources") or {}
        quality_cfg = cfg.get("quality") or {}

        self.policy = dict(sess["policy"])
        self.rc = clamp_run_constraints(self.policy.get("run_constraints"))
        self.pool_limit = FIXED_PENDING_POOL_LIMIT
        self.min_short_edge = int(quality_cfg.get("min_short_edge", 720))
        self.min_pixels = int(quality_cfg.get("min_pixels", 600000))
        self.max_aspect_ratio = float(quality_cfg.get("max_aspect_ratio", 3.2))
        self.use_default_site_score = bool(quality_cfg.get("use_default_site_score", True))
        global_excludes = sources_cfg.get("global_exclude_tags")
        self.global_excludes: list[str] = (
            global_excludes if isinstance(global_excludes, list) else list(DEFAULT_QUALITY_EXCLUDE_TAGS)
        )

        self.wanderer = BooruWanderer(
            sources_cfg,
            auth_cfg=cfg.get("auth") or {},
            on_cooldown=self._on_cooldown,
        )
        self.staging_dir = os.path.join(plugin_dir, "data", "staging", sid)
        sess_stats_init = dict(sess.get("stats") or {})
        self.wanderer.load_page_state(sess_stats_init.get("page_state") or {})

        self.dedup_index = LibraryDedupIndex(
            hunter_db_path=os.path.join(plugin_dir, "data", "hunter.db"),
            pixiv_db_path=os.path.join(project_root, "plugins", "pixiv", "data", "pixiv.db"),
            library_root=resolve_hunter_library_root(plugin_dir, cfg),
        )
        self.sites = self._resolve_sites(sources_cfg)

        self.started_at = time.monotonic()
        self.throughput_meter = SlidingThroughputMeter(window_sec=15.0, started_at=self.started_at)
        init_counts = store.get_session_decision_counts(sid)
        self.initial_accepted = int(init_counts.get("accepted", 0))

        self.staged_this_run = 0
        self.seen_this_run = 0
        self.ranked_dropped_this_run = 0
        self.last_status_emit = 0.0
        self.raw_site_counts: Counter[str] = Counter()
        self.reject_reasons: Counter[str] = Counter()
        self.pages_fetched_since_reset = 0

        # 方案 A：本轮全程内存去重集合；分站内存排序池（Pixiv 送最高并同步删最低，Danbooru 不淘汰低分）
        self.seen_run_keys: set[str] = set()
        self.staged_keys: set[str] = set()
        self.rank_pool = SiteRankPoolManager()
        self.last_tag_sig = _policy_tag_signature(self.policy)
        self.last_logged_queries: dict[str, str] = {}
        self.dl_sem = asyncio.Semaphore(6)

    def _on_cooldown(self, sec: float) -> None:
        emit_event(
            "hunt_mascot_state",
            {"session_id": self.sid, "mascot_state": "chewing_gum", "cooldown_sec": round(sec, 1)},
        )

    def _resolve_sites(self, sources_cfg: dict[str, Any]) -> list[str]:
        enabled_sites = sources_cfg.get("enabled")
        raw_sites = (
            [str(s).strip().lower() for s in enabled_sites if str(s).strip()]
            if isinstance(enabled_sites, list) and enabled_sites
            else ["pixiv", "danbooru"]
        )
        sites = [s for s in raw_sites if get_source(s) is not None] or ["pixiv", "danbooru"]
        if "pixiv" not in sites:
            sites.insert(0, "pixiv")

        if "pixiv" in sites and not self.wanderer.pixiv_cookies:
            emit_event(
                "log",
                {
                    "level": "INFO",
                    "message": (
                        f"[会话 {self.sid}] 未检测到 Pixiv 登录态 Cookies，本轮跳过 Pixiv 图源"
                        "（可在 Cats → Pixiv 核心配置中点击「更新 Cookies」启用）"
                    ),
                },
            )
            sites = [s for s in sites if s != "pixiv"]
        return sites

    def accepted_this_run(self) -> int:
        cur = self.store.get_session_decision_counts(self.sid)
        return max(0, int(cur.get("accepted", 0)) - self.initial_accepted)

    def pending_count(self) -> int:
        cur = self.store.get_session_decision_counts(self.sid)
        return int(cur.get("pending", 0))

    def reload_live_policy(self) -> bool:
        """运行中热加载最新会话策略；若正/负标签或词表变化返回 True（提示清空排序池并重置翻页）。"""
        latest = self.store.get_session(self.sid)
        if not latest:
            return False
        next_pol = dict(latest.get("policy") or {})
        next_rc = clamp_run_constraints(next_pol.get("run_constraints"))
        next_sig = _policy_tag_signature(next_pol)

        tags_changed = next_sig != self.last_tag_sig
        self.policy = next_pol
        self.rc = next_rc

        if tags_changed:
            self.last_tag_sig = next_sig
            self.wanderer.clear_exhausted_sites()
            self.wanderer.last_site_queries.clear()
            self.last_logged_queries.clear()
            cleared_keys = self.rank_pool.clear()
            for ck in cleared_keys:
                if ck not in self.staged_keys:
                    self.seen_run_keys.discard(ck)
            emit_event(
                "log",
                {
                    "level": "INFO",
                    "message": (
                        f"[会话 {self.sid}] 检测到标签策略动态更新：正向={self.policy.get('positive_tags')} · "
                        f"排除={self.policy.get('negative_tags')}，已清空旧排序池（{len(cleared_keys)} 张）并切换新标签继续捕猎"
                    ),
                },
            )
        return tags_changed

    def emit_hunter_status(self, *, state: str = "running", page_num: int = 1, force: bool = False) -> None:
        _emit_hunter_status_impl(self, state=state, page_num=page_num, force=force)

    async def wait_if_pool_full(self, page_num: int) -> tuple[bool, bool]:
        """当待审核池达到上限（pool_limit）时暂停拉新，等待用户审核消化低于上限后自动继续。"""
        notified = False
        tags_changed_while_waiting = False
        while not self.stop_ev.is_set():
            if not await _wait_if_paused(self.stop_ev, self.paused_ev):
                return False, tags_changed_while_waiting
            if self.reload_live_policy():
                tags_changed_while_waiting = True
            pend = self.pending_count()
            if pend < self.pool_limit:
                if notified:
                    emit_event("hunt_mascot_state", {"session_id": self.sid, "mascot_state": "hunting"})
                    emit_event(
                        "log",
                        {
                            "level": "INFO",
                            "message": f"[会话 {self.sid}] 待审核池已空出（当前 {pend}/{self.pool_limit}），自动恢复捕猎",
                        },
                    )
                return True, tags_changed_while_waiting
            if not notified:
                notified = True
                emit_event("hunt_mascot_state", {"session_id": self.sid, "mascot_state": "paused"})
                emit_event(
                    "log",
                    {
                        "level": "INFO",
                        "message": (
                            f"[会话 {self.sid}] 待审核池已达上限 ({pend}/{self.pool_limit})，暂停捕猎等待审核；"
                            "审核消化至低于上限后将自动继续"
                        ),
                    },
                )
                self.emit_hunter_status(state="running", page_num=page_num, force=True)
            await asyncio.sleep(0.8)
        return False, tags_changed_while_waiting

    async def _wait_until_policy_changed(self, page_num: int) -> bool:
        """当所有启用图站均已由页数计算确认耗尽且排序池为空时暂挂等待改标签；修改标签返回 True，手动停止返回 False。"""
        query_parts = [
            f"{s}=[{self.wanderer.last_site_queries.get(s) or '无'}]" for s in self.sites
        ]
        query_hint = " · ".join(query_parts) if query_parts else "无"
        emit_event("hunt_mascot_state", {"session_id": self.sid, "mascot_state": "paused"})
        emit_event(
            "log",
            {
                "level": "INFO",
                "message": (
                    f"[会话 {self.sid}] 所有启用图站的全部有效页面已搜索完毕（最后检索词：{query_hint}），"
                    "已暂挂等待调整标签；修改标签后将自动清空耗尽状态并恢复捕猎，点击停止可退出"
                ),
            },
        )
        self.emit_hunter_status(state="running", page_num=page_num, force=True)
        while not self.stop_ev.is_set():
            if not await _wait_if_paused(self.stop_ev, self.paused_ev):
                return False
            if self.reload_live_policy():
                emit_event("hunt_mascot_state", {"session_id": self.sid, "mascot_state": "hunting"})
                emit_event(
                    "log",
                    {
                        "level": "INFO",
                        "message": f"[会话 {self.sid}] 检测到新标签策略，已清空耗尽状态并重置翻页，自动恢复捕猎",
                    },
                )
                return True
            await asyncio.sleep(0.8)
        return False

    async def run(self) -> None:
        emit_event("hunt_mascot_state", {"session_id": self.sid, "mascot_state": "hunting"})
        emit_event(
            "log",
            {
                "level": "INFO",
                "message": (
                    f"[会话 {self.sid}] 开始捕猎：正向={self.policy.get('positive_tags')} · "
                    f"待审核池上限={self.pool_limit} 张（初选通过后按站点热度降序入内存池，"
                    "Pixiv 送最高并同步淘汰最低分，Danbooru 不淘汰低分，入库时下载原图）"
                ),
            },
        )
        self.emit_hunter_status(state="running", page_num=1, force=True)

        from core.plugin_sdk import build_httpx_proxy_kwargs, resolve_plugin_proxy_settings

        proxy_url, use_system_proxy = resolve_plugin_proxy_settings(
            self._plugin_cfg,
            project_root=self.project_root,
        )
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=25.0, write=15.0, pool=10.0),
            headers={"User-Agent": DEFAULT_UA},
            follow_redirects=True,
            limits=httpx.Limits(max_connections=24, max_keepalive_connections=12),
            **build_httpx_proxy_kwargs(proxy_url, use_system_proxy),
        ) as client:
            page = 1
            while not self.stop_ev.is_set():
                can_go, changed_wait = await self.wait_if_pool_full(page)
                if not can_go:
                    break
                if changed_wait or self.reload_live_policy():
                    page = 1
                    self.pages_fetched_since_reset = 0

                pos_tags_list = list(self.policy.get("positive_tags") or [])
                neg_tags_list = list(self.policy.get("negative_tags") or [])
                session_lexicon = (
                    self.policy.get("tag_lexicon") if isinstance(self.policy.get("tag_lexicon"), dict) else None
                )

                if not pos_tags_list:
                    emit_event(
                        "log",
                        {
                            "level": "INFO",
                            "message": f"[会话 {self.sid}] 当前正向标签为空，等待通过对话或策略栏添加标签...",
                        },
                    )
                    await asyncio.sleep(1.2)
                    continue

                emit_event("hunt_mascot_state", {"session_id": self.sid, "mascot_state": "hunting"})
                self.emit_hunter_status(state="running", page_num=page)

                # 按需补货：跳过已由页数计算确认抽尽的站点；冷启动至少抓 2 页，之后仅对排序池低于 45 张的站点发起拉页
                active_sites = [s for s in self.sites if not self.wanderer.is_site_exhausted(s)]
                if self.pages_fetched_since_reset < 2:
                    sites_to_fetch = list(active_sites)
                else:
                    sites_to_fetch = [s for s in active_sites if self.rank_pool.site_count(s) < 45]

                if sites_to_fetch:
                    raw_cands = await fetch_sites_and_filter(
                        self,
                        client,
                        sites_to_fetch,
                        pos_tags_list=pos_tags_list,
                        neg_tags_list=neg_tags_list,
                        session_lexicon=session_lexicon,
                        page=page,
                    )
                    page += 1
                    if page % 3 == 0:
                        cur_st = dict((self.store.get_session(self.sid) or {}).get("stats") or {})
                        cur_st["page_state"] = self.wanderer.export_page_state()
                        self.store.update_session(self.sid, {"stats": cur_st})

                    all_exhausted_now = all(self.wanderer.is_site_exhausted(s) for s in self.sites)
                    if not raw_cands and self.rank_pool.total_size() == 0:
                        if all_exhausted_now:
                            if await self._wait_until_policy_changed(page):
                                page = 1
                                self.pages_fetched_since_reset = 0
                                continue
                            break
                        # 未全部耗尽但本次无返回（如瞬态网络/限速失败），短暂让出事件循环后继续翻页
                        await asyncio.sleep(0.5)
                        continue
                elif all(self.wanderer.is_site_exhausted(s) for s in self.sites) and self.rank_pool.total_size() == 0:
                    if await self._wait_until_policy_changed(page):
                        page = 1
                        self.pages_fetched_since_reset = 0
                        continue
                    break

                # 冷启动蓄水判断：至少抓满 2 页，或任一站点已达 20 张，或全部站点已耗尽/无需补页且池非空
                all_exhausted = all(self.wanderer.is_site_exhausted(s) for s in self.sites)
                ready_to_emit = (
                    self.pages_fetched_since_reset >= 2
                    or any(self.rank_pool.site_count(s) >= 20 for s in self.sites)
                    or (not sites_to_fetch and self.rank_pool.total_size() > 0)
                    or (all_exhausted and self.rank_pool.total_size() > 0)
                )
                if not ready_to_emit or self.rank_pool.total_size() == 0:
                    self.emit_hunter_status(state="running", page_num=page)
                    continue

                if await drain_rank_pool(self, client, page):
                    page = 1
                    self.pages_fetched_since_reset = 0

        finalize_hunt_session(self)


async def run_hunt_session(
    *,
    sid: str,
    stop_ev: threading.Event,
    paused_ev: threading.Event,
    plugin_dir: str = PLUGIN_DIR,
    project_root: str = PROJECT_ROOT,
) -> None:
    db_path = os.path.join(plugin_dir, "data", "hunter_sessions.db")
    store = HunterSessionStore(db_path)
    try:
        sess = store.get_session(sid)
        # 若未找到对应持久化会话（如单元测试占位槽位），保持保活响应 PAUSE/RESUME/STOP
        if sess is None:
            emit_event("hunt_mascot_state", {"session_id": sid, "mascot_state": "starting"})
            await asyncio.sleep(0.2)
            if not stop_ev.is_set():
                emit_event("hunt_mascot_state", {"session_id": sid, "mascot_state": "hunting"})
            while not stop_ev.is_set():
                await asyncio.sleep(0.25)
            return

        emit_event("hunt_mascot_state", {"session_id": sid, "mascot_state": "starting"})
        await asyncio.sleep(0.2)
        if stop_ev.is_set():
            return

        runner = HuntSessionRunner(
            sid=sid,
            store=store,
            sess=sess,
            stop_ev=stop_ev,
            paused_ev=paused_ev,
            plugin_dir=plugin_dir,
            project_root=project_root,
        )
        await runner.run()
    finally:
        store.close_all()
