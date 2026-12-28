"""抖音单标签页 CDP 抓包、省流拦截与拟人滚动控制器 (plugins/douyin/tab_controller.py)。

严格规则（docs/douyin-protocol-spec.md）：
- 仅拦截图片与视频 CDN 省流，严禁拦截 douyin.com 主域脚本/API 与 passport 风控脚本；
- 严格忽略 GET /aweme/v1/web/aweme/favorite/（喜欢列表），绝不混入收藏夹采集。
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import json
import random
import re
import time
from typing import Any

from core.creeper import logger

try:
    from . import config
    from .cdp_client import CDPClient, _TabHandle
    from .parser import DouyinCollection, DouyinProfile, parse_collects_list, parse_other_profile, parse_self_profile
except ImportError:
    import config
    from cdp_client import CDPClient, _TabHandle
    from parser import DouyinCollection, DouyinProfile, parse_collects_list, parse_other_profile, parse_self_profile

# 目标业务接口正则
RE_PROFILE_SELF = re.compile(r"/aweme/v1/web/user/profile/self/")
RE_PROFILE_OTHER = re.compile(r"/aweme/v1/web/user/profile/other/")
RE_COLLECTS_LIST = re.compile(r"/aweme/v1/web/collects/list/")
RE_COLLECTS_VIDEO_LIST = re.compile(r"/aweme/v1/web/collects/video/list/")
RE_LIST_COLLECTION = re.compile(r"/aweme/v1/web/aweme/listcollection/")
RE_AWEME_POST = re.compile(r"/aweme/v1/web/aweme/post/")
# 明确属于「喜欢」而非「收藏」，必须严格忽略
RE_FAVORITE_EXCLUDED = re.compile(r"/aweme/v1/web/aweme/favorite/")

# 阶段二实测通过的零风控省流拦截规则（仅屏蔽大体积图片与视频 CDN）
BLOCKED_IMAGE_PATTERNS = [
    "*://*.douyinpic.com/*",
    "*://*.byteimg.com/*",
    "*.webp*",
    "*.jpeg*",
    "*.jpg*",
]
BLOCKED_VIDEO_PATTERNS = [
    "*://*.douyinvod.com/*",
    "*://*.zjcdn.com/*",
    "*://*.snssdk.com/aweme/v1/play/*",
    "*.mp4*",
]


# 触底重试时的渐进回拉像素距离，用于重新触发虚拟列表/IntersectionObserver
_RETRY_PULLBACKS = (480, 900, 1500)

# 共享容器探测脚本：避开左侧导航栏，优先命中抖音主滚动容器，最后才回退到 window
_FIND_SCROLL_TARGET_JS = (
    "function findScrollTarget(){"
    "  var vw = window.innerWidth || document.documentElement.clientWidth || 1280;"
    "  var vh = window.innerHeight || document.documentElement.clientHeight || 900;"
    "  var root = document.scrollingElement || document.documentElement;"
    "  var minW = Math.min(320, vw * 0.35), minH = Math.min(200, vh * 0.35);"
    "  function isScrollableInner(el){"
    "    if (!el || el === document.documentElement || el === document.body) return false;"
    "    if (el.closest && el.closest('#douyin-navigation, nav, [role=\"navigation\"]')) return false;"
    "    if (el.scrollHeight <= el.clientHeight + 20 || el.clientHeight < minH) return false;"
    "    var r = el.getBoundingClientRect();"
    "    if (r.width < minW || r.height < minH || r.right <= 0 || r.bottom <= 0) return false;"
    "    var oy = getComputedStyle(el).overflowY;"
    "    return oy === 'auto' || oy === 'scroll' || oy === 'overlay';"
    "  }"
    "  function pickBest(list){"
    "    var best = null, bestScore = -1;"
    "    for (var i = 0; i < list.length; i++){"
    "      var el = list[i];"
    "      if (!isScrollableInner(el)) continue;"
    "      var r = el.getBoundingClientRect();"
    "      var score = r.width * (el.scrollHeight - el.clientHeight);"
    "      if (score > bestScore){ best = el; bestScore = score; }"
    "    }"
    "    return best;"
    "  }"
    "  var target = pickBest(document.querySelectorAll('.route-scroll-container, .parent-route-container, #douyin-right-container'));"
    "  if (!target){"
    "    var anchors = ['#user_detail_element', '[data-e2e=\"user-post-list\"]', '[data-e2e=\"user-favorite-list\"]', 'main'];"
    "    for (var a = 0; a < anchors.length && !target; a++){"
    "      var cur = document.querySelector(anchors[a]);"
    "      while (cur){"
    "        if (isScrollableInner(cur)){ target = cur; break; }"
    "        cur = cur.parentElement;"
    "      }"
    "    }"
    "  }"
    "  if (!target) target = pickBest(document.querySelectorAll('div, main, section'));"
    "  var isRoot = !target;"
    "  if (isRoot) target = root;"
    "  var wx, wy;"
    "  if (isRoot){"
    "    wx = Math.round(Math.max(260, vw * 0.55));"
    "    wy = Math.round(vh * 0.55);"
    "  } else {"
    "    var tr = target.getBoundingClientRect();"
    "    wx = Math.round(Math.min(vw - 24, Math.max(tr.left + 80, tr.left + tr.width * 0.5)));"
    "    wy = Math.round(Math.min(vh - 24, Math.max(tr.top + 80, tr.top + tr.height * 0.5)));"
    "  }"
    "  var desc = 'window';"
    "  if (!isRoot && target){"
    "    var cls = (typeof target.className === 'string' ? target.className : '').trim().split(/\\s+/).filter(Boolean).slice(0, 2).join('.');"
    "    desc = target.tagName.toLowerCase() + (target.id ? '#' + target.id : '') + (cls ? '.' + cls : '');"
    "    if (desc.length > 64) desc = desc.slice(0, 64);"
    "  }"
    "  return {target: target, isRoot: isRoot, root: root, vh: vh, wx: wx, wy: wy, desc: desc};"
    "}"
)

_MEASURE_SCROLL_STATE_JS = (
    "  var afterTop = getTop();"
    "  var afterSh = target ? target.scrollHeight : 0;"
    "  var afterCh = getCh();"
    "  var scrollable = afterSh > afterCh + 20;"
    "  var bodyLocked = isRoot && getComputedStyle(document.body).overflowY === 'hidden';"
    "  var atBottom = scrollable ? (afterTop + afterCh >= afterSh - 120) : (bodyLocked ? false : true);"
    "  return {top: Math.round(afterTop), height: Math.round(afterSh), atBottom: atBottom,"
    "    scrollable: scrollable, hidden: Boolean(document.hidden),"
    "    container: info.desc, wheelX: info.wx, wheelY: info.wy};"
)

_PROBE_SCROLL_JS = (
    "(function(){"
    + _FIND_SCROLL_TARGET_JS
    + "  var info = findScrollTarget();"
    "  var target = info.target, isRoot = info.isRoot, root = info.root, vh = info.vh;"
    "  var getTop = function(){ return isRoot ? (window.scrollY || (root ? root.scrollTop : 0) || 0) : target.scrollTop; };"
    "  var getCh = function(){ return isRoot ? Math.max(vh, (root ? root.clientHeight : 0) || 0) : target.clientHeight; };"
    + _MEASURE_SCROLL_STATE_JS
    + "})()"
)


@dataclass
class CapturedPacket:
    url: str
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: dict[str, Any] | None = None
    error: str = ""


class DouyinTab:
    """封装单个 Chrome 标签页的 CDP 抓包、省流屏蔽与拟人滚动操作。"""

    def __init__(self, cdp: CDPClient, handle: _TabHandle) -> None:
        self._cdp = cdp
        self.handle = handle
        self.session_id = handle.session_id
        self.broken = False
        self._closed = False
        self._listening = False
        self._listen_epoch = 0
        self._patterns: list[re.Pattern[str]] = []

        self._packet_queue: asyncio.Queue[CapturedPacket] = asyncio.Queue()
        self._inflight: dict[str, dict[str, Any]] = {}
        self._matched: dict[str, dict[str, Any]] = {}
        self._profile_reqs: dict[str, str] = {}  # req_id -> "self" | "other" | "collects"
        self._body_tasks: set[asyncio.Task[Any]] = set()
        self._fetching_bodies: dict[str, float] = {}

        self.self_profile: DouyinProfile | None = None
        self.other_profile: DouyinProfile | None = None
        self.passive_collects: list[DouyinCollection] = []
        self.self_profile_ready = asyncio.Event()
        self.other_profile_ready = asyncio.Event()
        self.blocked_media_count: int = 0
        self.last_scroll_at_bottom: bool = False
        self.last_scroll_delta: int = 0
        self.last_scroll_container: str = ""
        self.last_scroll_scrollable: bool = True
        self.last_scroll_hidden: bool = False
        self.last_scroll_used_wheel: bool = False
        self._last_wheel_point: tuple[int, int] = (640, 520)
        self._bottom_retry_streak: int = 0

        self._cdp.register_session(self.session_id, self._on_cdp_event)

    @property
    def has_packets(self) -> bool:
        return not self._packet_queue.empty()

    @property
    def has_inflight_request(self) -> bool:
        now = time.monotonic()
        for store in (self._inflight, self._matched):
            for rid in list(store.keys()):
                if now - float(store[rid].get("started_at", now)) > 90.0:
                    store.pop(rid, None)
        for rid in list(self._fetching_bodies.keys()):
            if now - self._fetching_bodies[rid] > 90.0:
                self._fetching_bodies.pop(rid, None)
        return bool(self._inflight or self._matched or self._fetching_bodies)

    def _on_cdp_event(self, method: str, params: dict[str, Any]) -> None:
        if self._closed or not self._listening:
            return
        if method == "Network.requestWillBeSent":
            self._on_request_will_be_sent(params)
        elif method == "Network.responseReceived":
            self._on_response_received(params)
        elif method == "Network.loadingFinished":
            self._on_loading_finished(params)
        elif method == "Network.loadingFailed":
            self._on_loading_failed(params)

    def _on_request_will_be_sent(self, params: dict[str, Any]) -> None:
        req_id = params.get("requestId")
        req = params.get("request") or {}
        url = str(req.get("url") or "")
        http_method = str(req.get("method") or "GET").upper()
        if not req_id or not url or http_method == "OPTIONS" or params.get("type") == "Preflight":
            return
        if RE_FAVORITE_EXCLUDED.search(url):
            return
        if any(p.search(url) for p in self._patterns):
            self._inflight[req_id] = {"url": url, "started_at": time.monotonic()}

    def _on_response_received(self, params: dict[str, Any]) -> None:
        req_id = params.get("requestId")
        resp = params.get("response") or {}
        url = str(resp.get("url") or "")
        status = int(resp.get("status") or 0)
        if not req_id or not url or params.get("type") == "Preflight" or status == 204:
            self._inflight.pop(req_id, None)
            return

        # 严格忽略喜欢列表接口
        if RE_FAVORITE_EXCLUDED.search(url):
            self._inflight.pop(req_id, None)
            return

        if RE_PROFILE_SELF.search(url):
            if status == 200:
                self._profile_reqs[req_id] = "self"
            return
        if RE_PROFILE_OTHER.search(url):
            if status == 200:
                self._profile_reqs[req_id] = "other"
            return
        if RE_COLLECTS_LIST.search(url) and not any(p is RE_COLLECTS_LIST for p in self._patterns):
            if status == 200:
                self._profile_reqs[req_id] = "collects"
            return

        if any(p.search(url) for p in self._patterns):
            inflight = self._inflight.pop(req_id, None)
            headers = {str(k).lower(): str(v) for k, v in (resp.get("headers") or {}).items()}
            self._matched[req_id] = {
                "url": url,
                "status": status,
                "headers": headers,
                "started_at": inflight["started_at"] if inflight else time.monotonic(),
            }
        else:
            self._inflight.pop(req_id, None)

    def _on_loading_finished(self, params: dict[str, Any]) -> None:
        req_id = params.get("requestId")
        if not req_id:
            return
        self._inflight.pop(req_id, None)

        kind = self._profile_reqs.pop(req_id, None)
        if kind:
            task = asyncio.create_task(self._fetch_aux_body(req_id, kind))
            self._body_tasks.add(task)
            task.add_done_callback(self._body_tasks.discard)
            return

        meta = self._matched.pop(req_id, None)
        if meta is not None:
            epoch = self._listen_epoch
            self._fetching_bodies[req_id] = float(meta.get("started_at", time.monotonic()))
            task = asyncio.create_task(self._fetch_packet_body(req_id, meta, epoch))
            self._body_tasks.add(task)
            task.add_done_callback(self._body_tasks.discard)

    def _on_loading_failed(self, params: dict[str, Any]) -> None:
        req_id = params.get("requestId")
        if not req_id:
            return
        if params.get("blockedReason") == "inspector":
            self.blocked_media_count += 1
        self._inflight.pop(req_id, None)
        self._profile_reqs.pop(req_id, None)
        meta = self._matched.pop(req_id, None)
        if meta is not None and not params.get("canceled"):
            self._packet_queue.put_nowait(
                CapturedPacket(
                    url=meta["url"],
                    status=int(meta.get("status") or 0),
                    headers=meta.get("headers") or {},
                    body=None,
                    error=str(params.get("errorText") or "loading_failed"),
                )
            )

    async def _read_response_json(self, req_id: str) -> dict[str, Any] | None:
        res = await self._cdp.send(
            "Network.getResponseBody",
            {"requestId": req_id},
            session_id=self.session_id,
            timeout=15.0,
        )
        raw = res.get("body") or ""
        if res.get("base64Encoded"):
            raw = base64.b64decode(raw).decode("utf-8", errors="replace")
        if not raw:
            return None
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None

    async def _fetch_aux_body(self, req_id: str, kind: str) -> None:
        try:
            data = await self._read_response_json(req_id)
            if kind == "self":
                prof = parse_self_profile(data)
                if prof is not None:
                    self.self_profile = prof
                    self.self_profile_ready.set()
            elif kind == "other":
                prof = parse_other_profile(data)
                if prof is not None:
                    self.other_profile = prof
                    self.other_profile_ready.set()
            elif kind == "collects":
                cols, _, _ = parse_collects_list(data)
                if cols:
                    existing = {c.collects_id for c in self.passive_collects}
                    for c in cols:
                        if c.collects_id not in existing:
                            self.passive_collects.append(c)
                            existing.add(c.collects_id)
        except Exception as ex:
            logger.debug("DouyinTab", "aux_body", f"读取辅助响应 ({kind}) 失败: {ex}")

    async def _fetch_packet_body(self, req_id: str, meta: dict[str, Any], epoch: int) -> None:
        try:
            body: dict[str, Any] | None = None
            err = ""
            if int(meta.get("status") or 0) == 200:
                try:
                    body = await self._read_response_json(req_id)
                except Exception as ex:
                    err = f"body_read_error:{ex}"
            if epoch == self._listen_epoch and self._listening:
                self._packet_queue.put_nowait(
                    CapturedPacket(
                        url=meta["url"],
                        status=int(meta.get("status") or 0),
                        headers=meta.get("headers") or {},
                        body=body,
                        error=err,
                    )
                )
        finally:
            self._fetching_bodies.pop(req_id, None)

    async def configure_bandwidth_blocking(self) -> None:
        urls: list[str] = []
        if getattr(config, "stub_browser_images", True):
            urls.extend(BLOCKED_IMAGE_PATTERNS)
        if getattr(config, "block_browser_videos", True):
            urls.extend(BLOCKED_VIDEO_PATTERNS)
        try:
            await self._cdp.send(
                "Network.setBlockedURLs",
                {"urls": urls},
                session_id=self.session_id,
                timeout=10.0,
            )
        except Exception as ex:
            logger.debug("DouyinTab", "block_urls", f"配置省流规则跳过: {ex}")

    async def start_listening(self, patterns: list[re.Pattern[str]]) -> None:
        self._listen_epoch += 1
        self._patterns = list(patterns)
        self._inflight.clear()
        self._matched.clear()
        self._profile_reqs.clear()
        self._fetching_bodies.clear()
        while not self._packet_queue.empty():
            try:
                self._packet_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._listening = True

    def stop_listening(self) -> None:
        self._listening = False
        self._listen_epoch += 1

    async def navigate(
        self,
        url: str,
        patterns: list[re.Pattern[str]] | None = None,
        *,
        settle_sec: float = 1.0,
    ) -> None:
        await self.configure_bandwidth_blocking()
        self.self_profile = None
        self.other_profile = None
        self.passive_collects = []
        self.last_scroll_at_bottom = False
        self.last_scroll_delta = 0
        self.last_scroll_container = ""
        self.last_scroll_scrollable = True
        self.last_scroll_hidden = False
        self.last_scroll_used_wheel = False
        self._bottom_retry_streak = 0
        self.self_profile_ready.clear()
        self.other_profile_ready.clear()
        await self.start_listening(patterns or [])
        await self._cdp.send(
            "Page.navigate",
            {"url": url},
            session_id=self.session_id,
            timeout=30.0,
        )
        if settle_sec > 0:
            await asyncio.sleep(settle_sec)

    async def wait_packets(self, timeout: float) -> list[CapturedPacket]:
        packets: list[CapturedPacket] = []
        try:
            first = await asyncio.wait_for(self._packet_queue.get(), timeout=timeout)
            packets.append(first)
        except asyncio.TimeoutError:
            return packets
        while not self._packet_queue.empty():
            try:
                packets.append(self._packet_queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return packets

    async def evaluate_js(
        self,
        expression: str,
        *,
        await_promise: bool = False,
        timeout: float = 20.0,
    ) -> Any:
        res = await self._cdp.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            session_id=self.session_id,
            timeout=timeout,
        )
        if res.get("exceptionDetails"):
            return None
        return (res.get("result") or {}).get("value")

    async def bring_to_front(self) -> bool:
        """将当前标签页置前，缓解后台标签页被节流导致的懒加载停滞。"""
        try:
            await self._cdp.send("Page.bringToFront", {}, session_id=self.session_id, timeout=5.0)
            return True
        except Exception:
            return False

    async def dispatch_mouse_wheel(
        self,
        delta_y: int = 900,
        *,
        x: int | None = None,
        y: int | None = None,
    ) -> bool:
        """向目标滚动区域发送原生 CDP mouseWheel 事件作为 JS 滚动失效时的兜底。"""
        wx, wy = (x, y) if (x is not None and y is not None) else self._last_wheel_point
        try:
            await self._cdp.send(
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseWheel",
                    "x": int(wx),
                    "y": int(wy),
                    "deltaX": 0,
                    "deltaY": int(delta_y),
                },
                session_id=self.session_id,
                timeout=5.0,
            )
            return True
        except Exception:
            return False

    async def scroll_human_step(self, *, retry_bottom: bool = False) -> tuple[int, int] | None:
        """容器感知拟人滚动一屏，必要时自动回退原生 CDP 滚轮，返回 (scrollTop, scrollHeight)。"""
        factor = random.uniform(0.85, 1.35)
        if retry_bottom:
            pullback = _RETRY_PULLBACKS[min(self._bottom_retry_streak, len(_RETRY_PULLBACKS) - 1)]
            self._bottom_retry_streak += 1
        else:
            pullback = 0
            self._bottom_retry_streak = 0
        retry_flag = "true" if retry_bottom else "false"
        js = (
            "(async function(){"
            + _FIND_SCROLL_TARGET_JS
            + "  var info = findScrollTarget();"
            "  var target = info.target, isRoot = info.isRoot, root = info.root, vh = info.vh;"
            "  var getTop = function(){ return isRoot ? (window.scrollY || (root ? root.scrollTop : 0) || 0) : target.scrollTop; };"
            "  var getCh = function(){ return isRoot ? Math.max(vh, (root ? root.clientHeight : 0) || 0) : target.clientHeight; };"
            "  var setTop = function(v){"
            "    if (isRoot){ window.scrollTo({top: v, behavior: 'instant'}); window.dispatchEvent(new Event('scroll')); }"
            "    else { target.scrollTop = v; target.dispatchEvent(new Event('scroll', {bubbles: false})); }"
            "  };"
            "  var beforeTop = getTop(), ch = getCh(), sh = target ? target.scrollHeight : 0;"
            f"  if ({retry_flag} && target) {{"
            f"    setTop(Math.max(0, sh - ch - {pullback}));"
            "    await new Promise(function(r){ setTimeout(r, 120); });"
            "    setTop(target.scrollHeight);"
            "  } else if (target) {"
            f"    var delta = Math.round(ch * {factor:.3f});"
            "    setTop(beforeTop + delta);"
            "    var midTop = getTop(), midSh = target.scrollHeight;"
            "    if (midTop + ch >= midSh - 120) setTop(midSh);"
            "  }"
            "  await new Promise(function(r){ setTimeout(r, 120); });"
            + "  var afterTop = getTop();"
            "  var afterSh = target ? target.scrollHeight : 0;"
            "  var afterCh = getCh();"
            "  var scrolled = Math.abs(afterTop - beforeTop);"
            "  var scrollable = afterSh > afterCh + 20;"
            "  var bodyLocked = isRoot && getComputedStyle(document.body).overflowY === 'hidden';"
            "  var atBottom = scrollable ? (afterTop + afterCh >= afterSh - 120) : (bodyLocked ? false : true);"
            "  return {top: Math.round(afterTop), height: Math.round(afterSh), atBottom: atBottom,"
            "    scrolled: Math.round(scrolled), scrollable: scrollable, hidden: Boolean(document.hidden),"
            "    container: info.desc, wheelX: info.wx, wheelY: info.wy};"
            "})()"
        )
        val = await self.evaluate_js(js, await_promise=True, timeout=8.0)
        if isinstance(val, dict):
            top = int(val.get("top", 0) or 0)
            height = int(val.get("height", 0) or 0)
            at_bottom = bool(val.get("atBottom", False))
            scrolled = int(val.get("scrolled", 0) or 0)
            scrollable = bool(val.get("scrollable", True))
            hidden = bool(val.get("hidden", False))
            container = str(val.get("container", "") or "")
            if val.get("wheelX") is not None and val.get("wheelY") is not None:
                self._last_wheel_point = (int(val["wheelX"]), int(val["wheelY"]))

            used_wheel = False
            need_wheel = (
                (scrolled == 0 and (not scrollable or not at_bottom))
                or (retry_bottom and self._bottom_retry_streak >= 2)
            )
            if need_wheel:
                if retry_bottom:
                    ok_up = await self.dispatch_mouse_wheel(-420)
                    await asyncio.sleep(0.12)
                    ok_down = await self.dispatch_mouse_wheel(1200)
                    used_wheel = ok_up or ok_down
                else:
                    used_wheel = await self.dispatch_mouse_wheel(900)
                if used_wheel:
                    await asyncio.sleep(0.15)
                    reval = await self.evaluate_js(_PROBE_SCROLL_JS, await_promise=False, timeout=5.0)
                    if isinstance(reval, dict):
                        new_top = int(reval.get("top", top) or 0)
                        new_height = int(reval.get("height", height) or 0)
                        new_at_bottom = bool(reval.get("atBottom", at_bottom))
                        new_scrollable = bool(reval.get("scrollable", scrollable))
                        new_hidden = bool(reval.get("hidden", hidden))
                        new_container = str(reval.get("container", container) or "")
                        if reval.get("wheelX") is not None and reval.get("wheelY") is not None:
                            self._last_wheel_point = (int(reval["wheelX"]), int(reval["wheelY"]))
                        scrolled = max(scrolled, abs(new_top - top))
                        if new_top > top or new_height > height:
                            self._bottom_retry_streak = 0
                        top, height = new_top, new_height
                        at_bottom, scrollable = new_at_bottom, new_scrollable
                        hidden, container = new_hidden, new_container

            self.last_scroll_at_bottom = at_bottom
            self.last_scroll_delta = scrolled
            self.last_scroll_container = container
            self.last_scroll_scrollable = scrollable
            self.last_scroll_hidden = hidden
            self.last_scroll_used_wheel = used_wheel
            return top, height
        if isinstance(val, list) and len(val) == 2:
            return int(val[0] or 0), int(val[1] or 0)
        return None

    async def scroll_to_bottom_retry(self) -> tuple[int, int] | None:
        """触底停滞时先小幅回弹再贴底，重新触发页面懒加载观察器。"""
        return await self.scroll_human_step(retry_bottom=True)

    async def cleanup(self) -> None:
        self._closed = True
        self._listening = False
        self._cdp.unregister_session(self.session_id)
        for task in list(self._body_tasks):
            if not task.done():
                task.cancel()
        self._body_tasks.clear()
