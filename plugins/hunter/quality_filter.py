"""
哈基米元数据初选过滤模块 (plugins/hunter/quality_filter.py)。

职责：
- 阶段一（初选硬门槛）：分辨率、总像素、宽高比、站点默认最低点赞数（Pixiv ≥ 100）、低质黑名单标签（支持用户正向标签豁免）
"""

from __future__ import annotations

from typing import Any

from .tag_resolver import TagResolver, default_tag_resolver

# 默认低质/非精良插画排除标签（若用户正向标签明确包含其中某项，则自动豁免）
DEFAULT_QUALITY_EXCLUDE_TAGS: list[str] = [
    "gore",
    "scat",
    "lowres",
    "bad_anatomy",
    "bad_hands",
    "bad_proportions",
    "sketch",
    "rough_sketch",
    "unfinished",
    "oekaki",
    "comic",
    "4koma",
    "speech_bubble",
    "translation_request",
    "photo",
    "3d",
    "pixel_art",
    "ai-generated",
    "stable_diffusion",
]

# 各图站默认最低热度/点赞门槛（Danbooru 已在搜索标签中通过 score:>= 分级过滤，Pixiv 过滤点赞数 < 100）
DEFAULT_SITE_MIN_SCORES: dict[str, int] = {
    "pixiv": 100,
}


def resolve_effective_exclude_tags(
    *,
    positive_tags: list[str],
    negative_tags: list[str],
    global_exclude_tags: list[str],
    session_lexicon: dict[str, Any] | None = None,
    tag_resolver: TagResolver | None = None,
) -> set[str]:
    """合并负向标签与全局排除标签并做跨语言等价词展开；若用户正向标签显式要求某标签则自动豁免。"""
    resolver = tag_resolver or default_tag_resolver()
    pos_low = resolver.expand_equivalent_tags(positive_tags or [], session_lexicon=session_lexicon)
    neg_low = resolver.expand_equivalent_tags(negative_tags or [], session_lexicon=session_lexicon)
    glob_low = resolver.expand_equivalent_tags(global_exclude_tags or [], session_lexicon=session_lexicon)
    return (glob_low - pos_low) | neg_low


def evaluate_candidate_precheck(
    cand: Any,
    *,
    positive_tags: list[str],
    negative_tags: list[str],
    global_exclude_tags: list[str],
    min_score: int | None = None,
    min_short_edge: int = 720,
    min_pixels: int = 600_000,
    max_aspect_ratio: float = 3.2,
    use_default_site_score: bool = True,
    session_lexicon: dict[str, Any] | None = None,
    tag_resolver: TagResolver | None = None,
) -> tuple[bool, str]:
    """
    阶段一初选硬过滤。返回 (passed, reject_reason)。
    """
    if not getattr(cand, "original_url", "") or not getattr(cand, "preview_url", ""):
        return False, "missing_url"

    tag_set = set()
    for raw_t in (getattr(cand, "tags", None) or []):
        s = str(raw_t or "").strip().lower()
        if s:
            tag_set.add(s)
            tag_set.add(s.replace("_", " "))
    excluded = resolve_effective_exclude_tags(
        positive_tags=positive_tags,
        negative_tags=negative_tags,
        global_exclude_tags=global_exclude_tags,
        session_lexicon=session_lexicon,
        tag_resolver=tag_resolver,
    )
    hit_bad = tag_set & excluded
    if hit_bad:
        return False, f"excluded_tag:{next(iter(hit_bad))}"

    # 分辨率与比例过滤（仅在图站返回了有效宽高时生效）
    w = int(getattr(cand, "width", 0) or 0)
    h = int(getattr(cand, "height", 0) or 0)
    if w > 0 and h > 0:
        short_edge = min(w, h)
        long_edge = max(w, h)
        if min_short_edge > 0 and short_edge < int(min_short_edge):
            return False, f"low_res:{w}x{h}"
        if min_pixels > 0 and (w * h) < int(min_pixels):
            return False, f"low_pixels:{w}x{h}"
        if max_aspect_ratio > 1.0 and (long_edge / max(1, short_edge)) > float(max_aspect_ratio):
            return False, f"extreme_aspect:{w}x{h}"

    # 热度分过滤：优先使用用户指定 min_score，否则启用各站点默认热度门槛
    site = str(getattr(cand, "source_site", "") or "").lower()
    effective_min_score: int | None = None
    if min_score is not None:
        effective_min_score = int(min_score)
    elif use_default_site_score:
        effective_min_score = DEFAULT_SITE_MIN_SCORES.get(site)

    cand_score = int(getattr(cand, "score", 0) or 0)
    if effective_min_score is not None and cand_score < effective_min_score:
        return False, f"low_score:{cand_score}<{effective_min_score}"

    return True, "ok"
