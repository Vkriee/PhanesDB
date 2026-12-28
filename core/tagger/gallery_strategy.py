"""图集自适应抽样、二轮补扫与站点/原站标签分级下限纯策略模块。"""

from __future__ import annotations

import json
from typing import Any, Callable, Iterable

from .engines.rating import RATING_SEVERITY, has_r18_tag

VALID_GALLERY_SAMPLING: tuple[str, ...] = ("adaptive", "sample_k", "all", "all_images", "cover_only")
_R18_SEVERITY = RATING_SEVERITY["r18"]


def normalize_gallery_sampling(value: str | None) -> str:
    """规范化图集抽样模式：缺省/未知回退 adaptive，all 归一为 all_images。"""
    raw = str(value or "adaptive").strip().lower()
    if raw == "all":
        return "all_images"
    return raw if raw in VALID_GALLERY_SAMPLING else "adaptive"


def _pick_evenly(items: list[dict[str, Any]], k: int) -> list[dict[str, Any]]:
    if k <= 0 or not items:
        return []
    if len(items) <= k:
        return list(items)
    if k == 1:
        return [items[len(items) // 2]]
    return [items[i] for i in sorted({round(i * (len(items) - 1) / (k - 1)) for i in range(k)})]


def select_work_media_for_tagging(
    media_rows: list[dict[str, Any]],
    *,
    is_gallery: bool,
    gallery_sampling: str = "adaptive",
    sample_k: int | None = None,
) -> list[dict[str, Any]]:
    """图集/非图集首轮抽样纯函数：非图集或 all_images 全量；图集封面+跳过前2后2中间自适应 5/7 张。"""
    if not media_rows:
        return []
    mode = normalize_gallery_sampling(gallery_sampling)
    if not is_gallery or mode == "all_images":
        return list(media_rows)
    if mode == "cover_only":
        return [media_rows[0]]
    n = len(media_rows)
    if n <= 6:
        return list(media_rows)
    mid_k = max(1, int(sample_k)) if (sample_k is not None and int(sample_k) > 0) else (7 if n > 60 else 5)
    return [media_rows[0]] + _pick_evenly(media_rows[3 : n - 2], mid_k)


def select_adaptive_followup_pages(
    media_rows: list[dict[str, Any]],
    already_media_ids: set[int],
    *,
    extra_k: int = 8,
) -> list[dict[str, Any]]:
    """自适应二轮补扫：从尚未扫描的页面中优先中后段均匀抽取最多 extra_k 张。"""
    if not media_rows or extra_k <= 0:
        return []
    k, seen = int(extra_k), {int(mid) for mid in already_media_ids}
    late_mid: list[dict[str, Any]] = []
    early: list[dict[str, Any]] = []
    for idx, row in enumerate(media_rows):
        raw_id = row.get("id")
        if raw_id is None or int(raw_id) in seen:
            continue
        (late_mid if idx >= 3 else early).append(row)
    if not late_mid and not early:
        return []
    if len(late_mid) >= k:
        return _pick_evenly(late_mid, k)
    picked_ids = {int(r["id"]) for r in late_mid} | {int(r["id"]) for r in _pick_evenly(early, k - len(late_mid))}
    return [r for r in media_rows if r.get("id") is not None and int(r["id"]) in picked_ids]


def parse_json_dict(raw: Any) -> dict[str, Any]:
    """安全解析 JSON 字典字段，异常或非 dict 返回空字典。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}
    return {}


def merge_origin_tags(tags_json_raw: Any, extra_tag_rows: Iterable[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """合并 works.tags_json 与 work_tags/tags 关系表原站标签并按小写名称去重。"""
    obj: Any = tags_json_raw
    if isinstance(tags_json_raw, str):
        text = tags_json_raw.strip()
        if text:
            try:
                obj = json.loads(text)
            except Exception:
                obj = []
        else:
            obj = []
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in (obj if isinstance(obj, list) else ()):
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("tag_name") or "").strip()
            entry: dict[str, Any] = item
        elif isinstance(item, str) and item.strip():
            name = item.strip()
            entry = {"name": name, "namespace": "general"}
        else:
            continue
        if name and name.lower() not in seen:
            seen.add(name.lower())
            merged.append(entry)
    for row in extra_tag_rows or ():
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or row.get("tag_name") or "").strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            merged.append(row)
    return merged


def evaluate_work_rating_floor(
    source_caps: Any,
    work_tags: list[dict[str, Any]] | None,
    extra_metadata: dict[str, Any] | None,
    *,
    tag_zh_resolver: Callable[[str, str], str] | None = None,
) -> str | None:
    """结合站点 manifest.rating_hints 与原站无置信度标签计算作品分级下限。"""
    candidates: list[str] = []
    hints = getattr(source_caps, "rating_hints", None)
    if isinstance(hints, dict):
        raw_default = hints.get("default_min_rating")
        norm_def = raw_default.strip().lower() if isinstance(raw_default, str) else ""
        floor_hint: str | None = norm_def if norm_def in RATING_SEVERITY else None
        overrides = hints.get("category_overrides")
        if isinstance(overrides, dict) and isinstance(extra_metadata, dict):
            raw_cat = extra_metadata.get("category")
            if isinstance(raw_cat, str) and raw_cat.strip():
                norm_ov = {
                    str(k).strip().lower(): (v.strip().lower() if isinstance(v, str) and v.strip().lower() in RATING_SEVERITY else None)
                    for k, v in overrides.items()
                    if str(k or "").strip()
                }
                cat_key = raw_cat.strip().lower()
                if cat_key in norm_ov:
                    floor_hint = norm_ov[cat_key]
        if floor_hint is not None:
            candidates.append(floor_hint)
    if work_tags and has_r18_tag(work_tags, tag_thresholds=None, tag_zh_resolver=tag_zh_resolver):
        candidates.append("r18")
    best: str | None = None
    best_sev = -1
    for lv in candidates:
        sev = RATING_SEVERITY.get(lv, -1)
        if sev > best_sev:
            best, best_sev = lv, sev
    return best


def apply_rating_floor(current_level: str | None, floor_level: str | None) -> str:
    """将分级下限应用到当前分级，严格只升不降（r18g > r18 > r15 > all_ages）。"""
    cur = str(current_level or "").strip().lower()
    flr = str(floor_level or "").strip().lower()
    return flr if RATING_SEVERITY.get(flr, -1) > RATING_SEVERITY.get(cur, -1) else cur


def max_rating_level(levels: Iterable[str | None]) -> str:
    """返回多个分级中严重度最高的一项；均无效时返回空字符串。"""
    best, best_sev = "", -1
    for raw in levels:
        lv = str(raw or "").strip().lower()
        sev = RATING_SEVERITY.get(lv, -1)
        if sev > best_sev:
            best, best_sev = lv, sev
    return best


def should_run_adaptive_round2(max_page_rating: str | None, floor_level: str | None) -> bool:
    """当首轮最高分级低于 r18 且分级下限低于 r18 时，触发自适应二轮补扫。"""
    return (
        RATING_SEVERITY.get(str(max_page_rating or "").strip().lower(), -1) < _R18_SEVERITY
        and RATING_SEVERITY.get(str(floor_level or "").strip().lower(), -1) < _R18_SEVERITY
    )


def aggregate_wd14_tags_for_work(
    work_id: int,
    db_media_tags: list[tuple[int, str, float]],
    batch_by_mid: dict[int, list[dict[str, Any]]],
    existing_ns: dict[tuple[int, str], tuple[str, str]],
    *,
    is_gallery: bool = False,
    max_work_tags: int = 60,
) -> list[dict[str, Any]]:
    """纯函数聚合单作品多页 WD14 标签；图集保留全部标签，非图集按 score 降序截断至 max_work_tags。"""
    batch_mids = set(batch_by_mid.keys())
    agg: dict[str, list[Any]] = {}
    for mid, tname, sc in db_media_tags:
        if mid in batch_mids or not tname:
            continue
        tl = tname.lower()
        cur = agg.get(tl)
        if cur is None:
            ns, tr = existing_ns.get((work_id, tl), ("general", ""))
            agg[tl] = [tname, sc, ns, tr, {mid}]
        else:
            cur[4].add(mid)
            if sc > cur[1]:
                cur[1] = sc
    for mid, tlist in batch_by_mid.items():
        for td in tlist:
            tname = str(td.get("name") or td.get("tag_name") or "").strip()
            if not tname:
                continue
            tl, sc = tname.lower(), float(td.get("score") or 0.0)
            ns = str(td.get("namespace") or "general").strip().lower() or "general"
            tr = str(td.get("translated_name") or "").strip()
            cur = agg.get(tl)
            if cur is None:
                agg[tl] = [tname, sc, ns, tr, {mid}]
            else:
                cur[4].add(mid)
                if sc > cur[1]:
                    cur[0], cur[1], cur[2] = tname, sc, ns
                if tr and not cur[3]:
                    cur[3] = tr
    ranked = sorted(agg.values(), key=lambda x: (-float(x[1]), str(x[0]).lower()))
    if not is_gallery:
        ranked = ranked[:max_work_tags]
    return [
        {
            "work_id": work_id, "tag_name": tn, "translated_name": tr, "namespace": ns,
            "tag_source": "wd14", "score": round(float(sc), 6), "hit_pages": max(1, len(mids)),
        }
        for tn, sc, ns, tr, mids in ranked
    ]
