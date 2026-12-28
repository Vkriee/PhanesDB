"""
Twitter / X 标签页拟人化滚动、原生输入事件、渐进式回拉与限流等待混入 (plugins/twitter/tab_scroll.py)。
"""

from __future__ import annotations

import asyncio
import random
import time

from core.creeper import logger


class _TabScrollMixin:
    async def _scroll_bottom(self) -> int | None:
        js = """
        (() => {
            const doc = document.scrollingElement || document.documentElement || document.body;
            const sh = doc ? doc.scrollHeight : 0;
            window.scrollTo({top: sh, behavior: 'instant'});
            return sh;
        })()
        """
        try:
            val = await self._eval_js(js, timeout=5.0)
            return int(val) if isinstance(val, (int, float)) else None
        except Exception:
            return None

    async def _scroll_human_step(self, fast_mode: bool = False) -> int | None:
        """拟人化两段式滚动到底部：先下滚 55%~75% 剩余距离，短暂停顿后再触底并触发 scroll 事件"""
        if fast_mode:
            return await self._scroll_bottom()
        mid_ratio = random.uniform(0.55, 0.75)
        js_mid = f"""
        (() => {{
            const doc = document.scrollingElement || document.documentElement || document.body;
            const sh = doc ? doc.scrollHeight : 0;
            const ih = window.innerHeight || 800;
            const cur = window.scrollY || (doc ? doc.scrollTop : 0) || 0;
            const maxTop = Math.max(0, sh - ih);
            if (maxTop - cur > ih * 0.8) {{
                const mid = Math.floor(cur + (maxTop - cur) * {mid_ratio:.3f});
                window.scrollTo({{top: mid, behavior: 'instant'}});
                window.dispatchEvent(new Event('scroll'));
            }}
            return sh;
        }})()
        """
        try:
            await self._eval_js(js_mid, timeout=5.0)
        except Exception:
            pass
        await asyncio.sleep(random.uniform(0.08, 0.18))
        return await self._scroll_bottom()

    async def _dispatch_mouse_wheel(self, delta_y: int = 900, x: int = 500, y: int = 400) -> None:
        """发送原生 CDP 滚轮事件，比纯 JS scrollTo 更贴近真实用户操作"""
        try:
            await self._cdp.send(
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseWheel",
                    "x": max(50, int(x)),
                    "y": max(50, int(y)),
                    "deltaX": 0,
                    "deltaY": int(delta_y),
                },
                session_id=self.session_id,
                timeout=3.0,
            )
        except Exception:
            pass

    async def _dispatch_end_key(self) -> None:
        """发送 End 键滚到底部（兜底触发虚拟列表滚动回调）"""
        try:
            for ev_type in ("rawKeyDown", "keyUp"):
                await self._cdp.send(
                    "Input.dispatchKeyEvent",
                    {
                        "type": ev_type,
                        "key": "End",
                        "code": "End",
                        "windowsVirtualKeyCode": 35,
                        "nativeVirtualKeyCode": 35,
                    },
                    session_id=self.session_id,
                    timeout=3.0,
                )
        except Exception:
            pass

    async def _bring_to_front(self) -> None:
        """仅在后台标签页停滞时唤醒前台以解除 Chrome rAF / IntersectionObserver 节流"""
        try:
            await self._cdp.send("Page.bringToFront", session_id=self.session_id, timeout=5.0)
        except Exception:
            pass

    async def _scroll_nudge(self) -> None:
        """基础回拉并重新滚到底部"""
        await self._scroll_stepped_recovery(up_px=1500, steps=2, pause_sec=0.35, step_delay=0.15)

    async def _scroll_stepped_recovery(
        self,
        *,
        up_px: int,
        steps: int = 3,
        pause_sec: float = 0.45,
        step_delay: float = 0.18,
        viewport_w: int = 1000,
        viewport_h: int = 800,
        send_end_key: bool = False,
    ) -> None:
        """
        渐进式回拉恢复：
        先向上回拉足够距离（确保离开 X 底部 IntersectionObserver 的 rootMargin 预加载区间），
        短暂停顿让虚拟列表重置状态后，再分段平稳滚回底部并补发原生滚轮事件；
        若中途已有新数据包到达则立即中断恢复动作。
        """
        js_up = f"""
        (() => {{
            const doc = document.scrollingElement || document.documentElement || document.body;
            const sh = doc ? doc.scrollHeight : 0;
            const ih = window.innerHeight || {int(viewport_h)};
            const maxTop = Math.max(0, sh - ih);
            const cur = window.scrollY || (doc ? doc.scrollTop : 0) || 0;
            const pull = Math.min({int(up_px)}, Math.max(ih, Math.floor(maxTop * 0.6)));
            const target = Math.max(0, Math.min(cur, maxTop) - pull);
            window.scrollTo({{top: target, behavior: 'instant'}});
            window.dispatchEvent(new Event('scroll'));
            return target;
        }})()
        """
        try:
            start_y = await self._eval_js(js_up, timeout=5.0)
        except Exception:
            start_y = 0

        await asyncio.sleep(pause_sec)
        if not self._packet_queue.empty():
            return

        total_steps = max(1, int(steps))
        start_int = int(start_y) if isinstance(start_y, (int, float)) else 0
        for i in range(1, total_steps + 1):
            if not self._packet_queue.empty():
                return
            ratio = i / total_steps
            js_step = f"""
            (() => {{
                const doc = document.scrollingElement || document.documentElement || document.body;
                const sh = doc ? doc.scrollHeight : 0;
                const ih = window.innerHeight || {int(viewport_h)};
                const maxTop = Math.max(0, sh - ih);
                const target = {ratio:.4f} >= 0.999 ? sh : Math.floor({start_int} + (maxTop - {start_int}) * {ratio:.4f});
                window.scrollTo({{top: target, behavior: 'instant'}});
                window.dispatchEvent(new Event('scroll'));
            }})()
            """
            try:
                await self._eval_js(js_step, timeout=5.0)
            except Exception:
                break
            if i < total_steps:
                await asyncio.sleep(step_delay)

        if not self._packet_queue.empty():
            return
        await self._dispatch_mouse_wheel(delta_y=1200, x=viewport_w // 2, y=viewport_h // 2)
        if send_end_key and self._packet_queue.empty():
            await self._dispatch_end_key()

    async def _handle_rate_limit_wait(
        self, headers: dict[str, str], max_rl_wait: float, owner: str, reason: str = "HTTP 429"
    ) -> None:
        wait_sec = 60.0
        reset_raw = headers.get("x-rate-limit-reset")
        if reset_raw:
            try:
                wait_sec = max(5.0, float(reset_raw) - time.time() + 3.0)
            except ValueError:
                pass
        wait_sec = min(wait_sec, max_rl_wait)
        logger.warning(
            owner,
            "rate_limit",
            f"触发 X GraphQL 限流 ({reason})，等待 {wait_sec:.0f}s 后自动恢复...",
        )
        await asyncio.sleep(wait_sec)
        await self.click_retry_if_present()
        await self._scroll_stepped_recovery(up_px=2500, steps=3, pause_sec=0.45, step_delay=0.18)
