"""
哈基米内存分站排序池 (plugins/hunter/rank_pool.py)。

职责：
- 第一道硬过滤通过后，按图站（danbooru / pixiv 等）各自维护内存有序候选池（此时不下载压缩图）
- 按图站热度分（Danbooru score / Pixiv 点赞数）从高到低排序，同分按发布时间降序
- 每次从非空站点轮询弹出得分/点赞最高的 1 张进入待审池；仅 Pixiv 在送入待审时同步淘汰该站排名最低的 1 张，Danbooru 不淘汰低分作品
"""

from __future__ import annotations

from typing import Any


def _candidate_sort_key(cand: Any) -> tuple[int, int]:
    return (
        int(getattr(cand, "score", 0) or 0),
        int(getattr(cand, "published_at", 0) or 0),
    )


def format_candidate_score_label(cand: Any) -> str:
    """生成用于待审区展示与入库摘要的图站热度标签。"""
    site = str(getattr(cand, "source_site", "") or "").strip().lower()
    score = int(getattr(cand, "score", 0) or 0)
    if site == "pixiv":
        return f"Pixiv 点赞 {score:,}"
    if site == "danbooru":
        return f"Danbooru 分数 {score:,}"
    site_name = site.upper() if site else "站点"
    return f"{site_name} 热度 {score:,}"


class SiteRankPoolManager:
    """分站独立内存排序池：按热度降序存储，支持非空轮询出最高与同步淘汰最低。"""

    def __init__(self) -> None:
        self._pools: dict[str, list[Any]] = {}
        self._keys: set[str] = set()
        self._rr_idx: int = 0

    @staticmethod
    def _key_of(cand: Any) -> str:
        site = str(getattr(cand, "source_site", "") or "").strip().lower()
        wid = str(getattr(cand, "source_work_id", "") or "").strip()
        return f"{site}:{wid}"

    def add_candidates(self, candidates: list[Any]) -> int:
        """将通过第一道过滤的候选按站点放入排序池并保持降序，返回实际新增张数。"""
        touched: set[str] = set()
        added = 0
        for cand in candidates or []:
            site = str(getattr(cand, "source_site", "") or "").strip().lower()
            if not site:
                continue
            key = self._key_of(cand)
            if key in self._keys:
                continue
            self._keys.add(key)
            self._pools.setdefault(site, []).append(cand)
            touched.add(site)
            added += 1

        for site in touched:
            self._pools[site].sort(key=_candidate_sort_key, reverse=True)
        return added

    def pop_highest_round_robin(self, sites: list[str]) -> tuple[str, Any] | None:
        """按非空站点轮询，从下一个非空站点的排序池弹出得分/点赞最高的 1 张候选。"""
        ordered = [str(s).strip().lower() for s in (sites or []) if str(s).strip()]
        if not ordered:
            ordered = list(self._pools.keys())
        if not ordered:
            return None

        n = len(ordered)
        start = self._rr_idx % n
        for offset in range(n):
            idx = (start + offset) % n
            site = ordered[idx]
            pool = self._pools.get(site)
            if pool:
                cand = pool.pop(0)
                self._keys.discard(self._key_of(cand))
                self._rr_idx = (idx + 1) % n
                return site, cand
        return None

    def drop_lowest(self, site: str) -> Any | None:
        """同步删除指定站点排序池中排名最低的 1 张候选（池空则返回 None）。"""
        s = str(site or "").strip().lower()
        pool = self._pools.get(s)
        if not pool:
            return None
        dropped = pool.pop()
        self._keys.discard(self._key_of(dropped))
        return dropped

    def clear(self) -> list[str]:
        """清空所有站点排序池，返回被移除的候选键列表（用于标签热更新后释放未展示去重键）。"""
        removed = list(self._keys)
        self._pools.clear()
        self._keys.clear()
        self._rr_idx = 0
        return removed

    def site_count(self, site: str) -> int:
        return len(self._pools.get(str(site or "").strip().lower()) or ())

    def site_counts(self, sites: list[str] | None = None) -> dict[str, int]:
        if sites:
            return {str(s).strip().lower(): self.site_count(s) for s in sites if str(s).strip()}
        return {k: len(v) for k, v in self._pools.items()}

    def total_size(self) -> int:
        return sum(len(v) for v in self._pools.values())

    def summary_text(self, sites: list[str] | None = None) -> str:
        counts = self.site_counts(sites)
        if not counts:
            return "空"
        return " · ".join(f"{k} {v} 张" for k, v in counts.items())
