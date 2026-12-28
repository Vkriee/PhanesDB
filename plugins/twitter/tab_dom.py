"""
Twitter / X 标签页导航、DOM 状态采样与页面报错/重试巡检混入 (plugins/twitter/tab_dom.py)。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import config
from core.creeper import logger


class _TabDOMMixin:
    async def _eval_js(self, expression: str, timeout: float = 10.0) -> Any:
        res = await self._cdp.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True},
            session_id=self.session_id,
            timeout=timeout,
        )
        return (res.get("result") or {}).get("value")

    async def reload(self, *, ignore_cache: bool = True) -> None:
        """强制刷新当前标签页（保留当前监听状态，解决页面命中 SPA/内存缓存导致首屏未发包问题）。"""
        timeout = float(getattr(config, "page_load_timeout", 25.0))
        await self._cdp.send(
            "Page.reload",
            {"ignoreCache": bool(ignore_cache)},
            session_id=self.session_id,
            timeout=timeout,
        )

    async def _bootstrap_spa_shell(self, max_wait: float = 8.0) -> str:
        """
        冷标签页首次进入时先引导至 x.com/home 建立新版 X 客户端 SPA 壳，
        避免直接冷导航 /likes 或 /media 落入 HTML SSR 流式注水而绕过客户端 GraphQL Fetch。
        """
        timeout = float(getattr(config, "page_load_timeout", 25.0))
        await self._cdp.send(
            "Page.navigate",
            {"url": "https://x.com/home"},
            session_id=self.session_id,
            timeout=timeout,
        )
        deadline = time.monotonic() + max(2.0, min(max_wait, timeout))
        js_ready = r"""
        (() => {
            const href = location.href || "";
            if (href.includes("/i/flow/login") || href.includes("/login")) {
                return { status: "login", href };
            }
            const onX = href.startsWith("https://x.com/") || href.startsWith("https://twitter.com/");
            const mounted = Boolean(
                onX &&
                document.readyState !== "loading" &&
                (window.__INITIAL_DATA__ || document.querySelector("main") || document.querySelector('[data-testid="primaryColumn"]'))
            );
            return { status: mounted ? "ready" : "loading", href };
        })()
        """
        last_href = ""
        while time.monotonic() < deadline:
            try:
                info = await self._eval_js(js_ready, timeout=4.0)
            except Exception:
                info = None
            if isinstance(info, dict):
                last_href = str(info.get("href") or "")
                st = info.get("status")
                if st == "login":
                    return last_href
                if st == "ready":
                    await asyncio.sleep(0.2)
                    return last_href
            await asyncio.sleep(0.15)
        return last_href

    def _has_network_activity(self) -> bool:
        return bool(
            self.profile_ready.is_set()
            or self.has_packets
            or self._inflight_requests
            or self._matched_requests
            or self._profile_requests
            or self._fetching_bodies
        )

    async def _spa_push_route(self, url: str, *, bounce_via_home: bool = False) -> bool:
        """在已驻留的 X SPA 中执行 history.pushState + popstate（同页重拉时经 /home 轻跳一次强制触发新 GraphQL Fetch）。"""
        if bounce_via_home:
            js_home = r"""
            (() => {
                try {
                    if (location.pathname !== "/home") {
                        window.history.pushState({}, "", "/home");
                        window.dispatchEvent(new PopStateEvent("popstate"));
                    }
                    return true;
                } catch (e) {
                    return false;
                }
            })()
            """
            try:
                await self._eval_js(js_home, timeout=4.0)
                await asyncio.sleep(0.25)
            except Exception:
                return False

        js_spa = f"""
        (() => {{
            try {{
                const target = new URL({json.dumps(url)}, location.origin);
                if (target.origin !== location.origin) return false;
                window.scrollTo({{top: 0, behavior: 'instant'}});
                if (location.pathname + location.search === target.pathname + target.search) {{
                    return false;
                }}
                window.history.pushState({{}}, '', target.pathname + target.search);
                window.dispatchEvent(new PopStateEvent('popstate'));
                return true;
            }} catch (e) {{
                return false;
            }}
        }})()
        """
        try:
            return bool(await self._eval_js(js_spa, timeout=4.0))
        except Exception:
            return False

    async def refresh_for_capture(self) -> None:
        """首屏未捕获到时间线数据包时的恢复：优先通过 SPA 轻跳重触发客户端 Fetch，避免冷刷新再次落入 SSR 吞包。"""
        target_url = str(getattr(self, "_last_target_url", "") or "").strip()
        cur_href = await self.current_url()
        if (
            target_url
            and cur_href.startswith(("https://x.com/", "https://twitter.com/"))
            and "/i/flow/login" not in cur_href
        ):
            switched = await self._spa_push_route(target_url, bounce_via_home=True)
            if switched:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if self._has_network_activity():
                        return
                    await asyncio.sleep(0.12)
        await self.reload(ignore_cache=False)

    async def get(self, url: str, *, allow_spa: bool = True) -> None:
        """
        优先复用已驻留的 X React/Relay SPA 执行客户端无刷新路由跳转 (history.pushState + popstate)，
        一方面减少 70%+ 背景 GraphQL 请求降低 429 概率，另一方面规避新版 X 冷导航走 HTML SSR 注水导致首屏不发 likesQuery/UserByScreenName Fetch；
        若尚未登录、引导失败或 SPA 路由未触发请求，则无缝回退至完整导航/强制刷新。
        """
        self._last_target_url = url
        timeout = float(getattr(config, "page_load_timeout", 25.0))
        cur_href = await self.current_url()
        is_target_home = url.rstrip("/").lower().endswith("/home")

        if allow_spa and not is_target_home:
            if not cur_href.startswith(("https://x.com/", "https://twitter.com/")):
                cur_href = await self._bootstrap_spa_shell()
            if cur_href.startswith(("https://x.com/", "https://twitter.com/")) and "/i/flow/login" not in cur_href:
                cur_low = cur_href.rstrip("/").lower()
                url_low = url.rstrip("/").lower()
                need_bounce = (
                    cur_low == url_low
                    or (url_low.endswith("/likes") and "/i/history" in cur_low)
                )
                switched = await self._spa_push_route(url, bounce_via_home=need_bounce)
                if switched:
                    spa_deadline = time.monotonic() + 6.0
                    while time.monotonic() < spa_deadline:
                        if self._has_network_activity():
                            return
                        await asyncio.sleep(0.12)
                    logger.debug("XTab", "navigate", f"SPA 无刷新路由未在 6.0s 内触发目标接口，回退完整导航: {url}")
            elif "/i/flow/login" in cur_href or "/login" in cur_href:
                return

        # 若当前标签页已停留在相同 URL，Page.navigate 可能被浏览器当作同文档缓存而不重发 GraphQL，改用强制刷新
        if cur_href and cur_href.rstrip("/").lower() == url.rstrip("/").lower():
            await self.reload(ignore_cache=True)
            return

        await self._cdp.send(
            "Page.navigate",
            {"url": url},
            session_id=self.session_id,
            timeout=timeout,
        )

    async def inspect_profile_dom(
        self, expected_xid: str = "", *, is_likes_page: bool = False
    ) -> dict[str, Any]:
        """直接从页面 DOM 与 window.__INITIAL_DATA__ 读取当前用户信息与就绪状态（同时兼容旧版 data-testid 与新版语义 DOM）。"""
        js = f"""
        (() => {{
            const expected = {json.dumps((expected_xid or "").strip().lower())};
            const isLikes = {json.dumps(bool(is_likes_page))};
            const href = location.href || "";
            const path = (location.pathname || "").toLowerCase();
            const primary =
                document.querySelector('[data-testid="primaryColumn"]') ||
                document.querySelector('main') ||
                document.body;

            const genericRe = /^(?:home|explore|history|notifications|messages|bookmarks|likes|profile|media|posts|photos|videos|timeline|x|主页|探索|历史记录|通知|私信|书签|喜欢|个人资料|媒体|帖子|照片|视频|时间线)$/i;
            const initData = (typeof window !== "undefined" && window.__INITIAL_DATA__ && typeof window.__INITIAL_DATA__ === "object")
                ? window.__INITIAL_DATA__
                : null;
            const viewerHandle = (initData && typeof initData.viewerScreenName === "string")
                ? initData.viewerScreenName.trim()
                : "";

            let handle = "";
            let displayName = "";
            let matchedHandle = false;

            // 1. 旧版 data-testid="UserName"
            const userNameEl = primary ? primary.querySelector('[data-testid="UserName"]') : null;
            if (userNameEl) {{
                const lines = (userNameEl.innerText || "")
                    .split(/\\r?\\n/)
                    .map(s => s.trim())
                    .filter(Boolean);
                for (const line of lines) {{
                    const m = line.match(/^@([A-Za-z0-9_]{{1,30}})$/);
                    if (m && !handle) {{
                        handle = m[1];
                        continue;
                    }}
                    if (!displayName && !line.startsWith("@")) {{
                        displayName = line;
                    }}
                }}
                if (!handle) {{
                    const mAll = (userNameEl.innerText || "").match(/@([A-Za-z0-9_]{{1,30}})/);
                    if (mAll) handle = mAll[1];
                }}
            }}

            // 2. 新版无 data-testid 语义 DOM（Likes /i/history/likes、画师头像 alt="@handle"、document.title）
            if (!handle && isLikes && (path.includes("/i/history") || path.includes("/likes")) && viewerHandle) {{
                handle = viewerHandle;
            }}
            if (!handle && primary) {{
                const avatarImg = primary.querySelector('img[alt^="@"]');
                if (avatarImg) {{
                    const m = (avatarImg.getAttribute("alt") || "").trim().match(/^@([A-Za-z0-9_]{{1,30}})$/);
                    if (m) handle = m[1];
                }}
            }}
            if (!handle) {{
                const titleM = (document.title || "").match(/\\(@([A-Za-z0-9_]{{1,30}})\\)/);
                if (titleM) handle = titleM[1];
            }}

            if (expected) {{
                matchedHandle = Boolean(handle && handle.toLowerCase() === expected);
                if (handle && !matchedHandle) {{
                    displayName = "";
                }}
            }}

            const urlMatchesTarget = Boolean(
                (expected && path.includes("/" + expected)) ||
                (isLikes && (path.includes("/likes") || path.includes("/i/history")))
            );

            if (!displayName && primary && (matchedHandle || urlMatchesTarget)) {{
                const headings = primary.querySelectorAll('h1, h2[role="heading"]');
                for (const h of headings) {{
                    const txt = (h.innerText || "").trim().replace(/\\s+/g, " ");
                    if (txt && !genericRe.test(txt)) {{
                        displayName = txt;
                        break;
                    }}
                }}
            }}
            if (!displayName && !isLikes && matchedHandle) {{
                const tm = (document.title || "").replace(/^\\(\\d+\\)\\s*/, "").match(/^(?:(?:Photos|Videos|Media|Posts)\\s+by\\s+)?(.+?)\\s*\\(@[A-Za-z0-9_]{{1,30}}\\)/i);
                if (tm && tm[1] && !genericRe.test(tm[1].trim())) {{
                    displayName = tm[1].trim();
                }}
            }}

            const legacyCells = primary ? primary.querySelectorAll('[data-testid="cellInnerDiv"]').length : 0;
            const articleCount = primary ? primary.querySelectorAll('article').length : 0;
            const mediaCount = primary ? primary.querySelectorAll('img[src*="pbs.twimg.com/media"], a[href*="/status/"]').length : 0;
            const cellCount = legacyCells || articleCount || mediaCount;

            let hasEmptyState = false;
            if (primary) {{
                const es = primary.querySelector('[data-testid="emptyState"]');
                if (es) {{
                    const st = window.getComputedStyle(es);
                    const rect = es.getBoundingClientRect();
                    if (st.display !== 'none' && st.visibility !== 'hidden' && rect.height > 0) {{
                        const txt = (es.innerText || "").trim();
                        if (!/something went wrong|try reloading|rate limit|出错|出了点问题|重试/i.test(txt)) {{
                            hasEmptyState = true;
                        }}
                    }}
                }}
            }}

            return {{
                url: href,
                handle,
                displayName,
                matchedHandle,
                urlMatchesTarget,
                cellCount,
                articleCount,
                mediaCount,
                hasEmptyState,
                viewerHandle,
            }};
        }})()
        """
        try:
            val = await self._eval_js(js, timeout=5.0)
            return val if isinstance(val, dict) else {}
        except Exception:
            return {}

    async def current_url(self) -> str:
        try:
            val = await self._eval_js("location.href || ''", timeout=5.0)
            return str(val) if val else ""
        except Exception:
            return ""

    async def check_page_error(self) -> str | None:
        """快速检测登录跳转、账号不存在、封禁或私密锁定页面（兼容旧版 emptyState 与新版无 data-testid DOM）"""
        js = r"""
        (() => {
            const href = location.href || "";
            if (href.includes("/i/flow/login") || href.includes("/login")) {
                return "需要登录 X 账号";
            }
            const errRe = /doesn['’]?t exist|account suspended|these posts are protected|posts are protected|suspended|不存在|已冻结|受保护|没有权限/i;
            const emptyState = document.querySelector('[data-testid="emptyState"]');
            if (emptyState) {
                const txt = (emptyState.innerText || "").trim();
                if (errRe.test(txt)) {
                    return txt.split("\n")[0].slice(0, 100);
                }
            }
            const main = document.querySelector('main');
            if (main && main.querySelectorAll('article').length === 0 && main.querySelectorAll('img[src*="pbs.twimg.com/media"]').length === 0) {
                const mainText = (main.innerText || "").trim();
                if (mainText.length < 600 && errRe.test(mainText)) {
                    const hitLine = mainText.split(/\r?\n/).map(s => s.trim()).find(s => errRe.test(s));
                    if (hitLine) return hitLine.slice(0, 100);
                }
            }
            return null;
        })()
        """
        try:
            val = await self._eval_js(js, timeout=5.0)
            return str(val) if val else None
        except Exception:
            return None

    async def _inspect_page_state(self) -> dict[str, Any] | None:
        """一次性采样页面滚动位置、加载动画、重试按钮、空状态及前后台可见性"""
        js = r"""
        (() => {
            const doc = document.scrollingElement || document.documentElement || document.body;
            const scrollY = window.scrollY || (doc ? doc.scrollTop : 0) || 0;
            const innerHeight = window.innerHeight || (doc ? doc.clientHeight : 0) || 800;
            const innerWidth = window.innerWidth || (doc ? doc.clientWidth : 0) || 1000;
            const scrollHeight = doc ? doc.scrollHeight : (document.body ? document.body.scrollHeight : 0);
            const distanceToBottom = Math.max(0, scrollHeight - (scrollY + innerHeight));
            const primary =
                document.querySelector('[data-testid="primaryColumn"]') ||
                document.querySelector('main') ||
                document.body;

            let hasSpinner = false;
            if (primary) {
                const bars = primary.querySelectorAll('[role="progressbar"]');
                for (const bar of bars) {
                    const st = window.getComputedStyle(bar);
                    if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') continue;
                    const rect = bar.getBoundingClientRect();
                    if (rect.width > 0 && rect.height > 0 && rect.bottom > 80) {
                        hasSpinner = true;
                        break;
                    }
                }
            }

            let hasRetry = false;
            let retryText = "";
            if (primary) {
                const retryRe = /^(retry|try again|reload|refresh|show more|load more|重试|再试一次|再试|重新加载|刷新|显示更多|加载更多)$/i;
                const buttons = primary.querySelectorAll('button, [role="button"]');
                for (const btn of buttons) {
                    if (btn.tagName === 'A') continue;
                    if (btn.closest('article') || btn.closest('aside') || btn.closest('nav') || btn.closest('[data-testid="UserCell"]')) continue;
                    if (btn.getAttribute('data-testid') === 'tweet-text-show-more-link') continue;
                    const st = window.getComputedStyle(btn);
                    if (st.display === 'none' || st.visibility === 'hidden') continue;
                    const rect = btn.getBoundingClientRect();
                    if (rect.width <= 0 || rect.height <= 0) continue;
                    const txt = (btn.innerText || "").trim().replace(/\s+/g, " ");
                    if (retryRe.test(txt)) {
                        hasRetry = true;
                        retryText = txt;
                        break;
                    }
                }
            }

            let hasEmptyState = false;
            let emptyText = "";
            if (primary && !hasRetry) {
                const es = primary.querySelector('[data-testid="emptyState"]');
                if (es) {
                    const st = window.getComputedStyle(es);
                    const rect = es.getBoundingClientRect();
                    if (st.display !== 'none' && st.visibility !== 'hidden' && rect.height > 0) {
                        const txt = (es.innerText || "").trim();
                        if (!/something went wrong|try reloading|rate limit|出错|出了点问题|重试/i.test(txt)) {
                            hasEmptyState = true;
                            emptyText = txt.split("\n")[0].slice(0, 80);
                        }
                    }
                }
            }

            const legacyCells = primary ? primary.querySelectorAll('[data-testid="cellInnerDiv"]').length : 0;
            const articleCount = primary ? primary.querySelectorAll('article').length : 0;
            const mediaItemCount = primary ? primary.querySelectorAll('img[src*="pbs.twimg.com/media"], a[href*="/status/"]').length : 0;
            const cellCount = legacyCells || articleCount || mediaItemCount;

            return {
                scrollY,
                innerHeight,
                innerWidth,
                scrollHeight,
                distanceToBottom,
                hasSpinner,
                hasRetry,
                retryText,
                hasEmptyState,
                emptyText,
                cellCount,
                articleCount,
                mediaItemCount,
                hidden: Boolean(document.hidden),
            };
        })()
        """
        try:
            val = await self._eval_js(js, timeout=5.0)
            return val if isinstance(val, dict) else None
        except Exception:
            return None

    async def click_retry_if_present(self) -> bool:
        """检测时间线主区域是否出现“重试/Retry/Try again/重新加载/显示更多”等恢复按钮并自动点击"""
        js = r"""
        (() => {
            const primary =
                document.querySelector('[data-testid="primaryColumn"]') ||
                document.querySelector('main') ||
                document.body;
            if (!primary) return false;
            const retryRe = /^(retry|try again|reload|refresh|show more|load more|重试|再试一次|再试|重新加载|刷新|显示更多|加载更多)$/i;
            const buttons = primary.querySelectorAll('button, [role="button"]');
            for (const btn of buttons) {
                if (btn.tagName === 'A') continue;
                if (btn.closest('article') || btn.closest('aside') || btn.closest('nav') || btn.closest('[data-testid="UserCell"]')) continue;
                if (btn.getAttribute('data-testid') === 'tweet-text-show-more-link') continue;
                const st = window.getComputedStyle(btn);
                if (st.display === 'none' || st.visibility === 'hidden') continue;
                const rect = btn.getBoundingClientRect();
                if (rect.width <= 0 || rect.height <= 0) continue;
                const txt = (btn.innerText || "").trim().replace(/\s+/g, " ");
                if (retryRe.test(txt)) {
                    btn.scrollIntoView({block: 'center', behavior: 'instant'});
                    btn.click();
                    return true;
                }
            }
            return false;
        })()
        """
        try:
            return bool(await self._eval_js(js, timeout=5.0))
        except Exception:
            return False

    _JS_EXTRACT_LOGGED_IN_HANDLE = r"""
        (() => {
            const href = location.href || "";
            if (href.includes("/i/flow/login") || href.includes("/login")) {
                return "__LOGIN_REQUIRED__";
            }
            const initData = (typeof window !== "undefined" && window.__INITIAL_DATA__ && typeof window.__INITIAL_DATA__ === "object")
                ? window.__INITIAL_DATA__
                : null;
            if (initData && typeof initData.viewerScreenName === "string" && initData.viewerScreenName.trim()) {
                return initData.viewerScreenName.trim();
            }
            const profLink = document.querySelector('a[data-testid="AppTabBar_Profile_Link"]');
            if (profLink) {
                const p = (profLink.getAttribute("href") || "").trim();
                const m = p.match(/^\/([A-Za-z0-9_]{1,30})(?:\/|$)/);
                if (m) return m[1];
            }
            const switcher = document.querySelector('[data-testid="SideNav_AccountSwitcher_Button"]');
            if (switcher) {
                const m = (switcher.innerText || "").match(/@([A-Za-z0-9_]{1,30})/);
                if (m) return m[1];
            }
            return "";
        })()
        """

    async def peek_logged_in_handle(self) -> str:
        """非阻塞单次尝试从当前已打开的 X 页面 DOM 提取登录账号 @screen_name（不跳转、不等待）。"""
        try:
            raw = await self._eval_js(self._JS_EXTRACT_LOGGED_IN_HANDLE, timeout=3.0)
        except Exception:
            return ""
        if not isinstance(raw, str) or not raw.strip() or raw == "__LOGIN_REQUIRED__":
            return ""
        return config.normalize_xid(raw)

    async def detect_logged_in_handle(self, timeout: float | None = None) -> str:
        """从当前已登录的 Chrome X 标签页提取登录账号的 @screen_name（不依赖用户手填目标账号）。"""
        wait_sec = float(timeout if timeout is not None else getattr(config, "page_load_timeout", 25.0))
        cur_url = (await self.current_url()).lower()
        if not cur_url.startswith(("https://x.com/", "https://twitter.com/")) or "/i/flow/login" in cur_url:
            await self.get("https://x.com/home", allow_spa=False)

        deadline = time.monotonic() + max(5.0, wait_sec)
        while time.monotonic() < deadline:
            try:
                raw = await self._eval_js(self._JS_EXTRACT_LOGGED_IN_HANDLE, timeout=5.0)
            except Exception:
                raw = ""
            if raw == "__LOGIN_REQUIRED__":
                return ""
            if isinstance(raw, str) and raw.strip():
                handle = config.normalize_xid(raw)
                if handle:
                    return handle
            await asyncio.sleep(0.35)
        return ""
