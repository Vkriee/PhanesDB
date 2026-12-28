# @role: 基于 WD14 四类概率与三层 R18 标签规则的内容分级映射器
"""基于 WD14 四类评分与三层精确 R18 标签规则的内容分级判定器。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

RATING_CLASSES: tuple[str, ...] = ("general", "sensitive", "questionable", "explicit")
RATING_SEVERITY: dict[str, int] = {"all_ages": 0, "r15": 1, "r18": 2, "r18g": 3}
NUDITY_R18_EN_SUBSTRINGS: tuple[str, ...] = ("nude", "naked")
NUDITY_R18_ZH_SUBSTRINGS: tuple[str, ...] = ("全裸", "裸体")
_DEFAULT_TAG_THRESHOLDS: dict[str, float] = {"general": 0.45, "character": 0.85}
_SPACE_RUN_RE = re.compile(r"\s+")
_R18_TOKEN_SPLIT_RE = re.compile(r"[_\-\s]+")

# Layer 1: 显式排除表（优先于精确匹配、词边界与中文子串规则）
R18_EXCLUDED_TAGS: frozenset[str] = frozenset({
    "no_nipples",
    "covered_nipples",
    "no_pussy",
    "no_testicles",
    "covered_penis",
    "covered_clitoris",
    "covered_testicles",
    "censored_text",
    "identity_censor",
    "hair_censor",
    "convenient_censoring",
    "out-of-frame_censoring",
    "tail_censor",
    "nude_cover",
    "topless",
    "topless_male",
    "mixed-sex_bathing",
    "same-sex_bathing",
    "bisexual_female",
    "sextuplets",
    "they_had_lots_of_sex_afterwards_(meme)",
    "twitter_strip_game_(meme)",
    "tied_up_(nonsexual)",
    "pasties",
    "heart_pasties",
    "star_pasties",
    "cross_pasties",
    "maebari",
    "heart_maebari",
    "covering_privates",
    "covering_breasts",
    "covering_crotch",
    "covering_nipples",
    "bandaids_on_nipples",
    "tape_on_nipples",
    "bandaid_on_pussy",
    "erection_under_clothes",
    "bare_pectorals",
    "bare_shoulders",
    "bare_legs",
    "bare_back",
    "bare_hips",
    "barefoot",
    # 词典全量审计检出的良性/非明示误报项
    "hands_in_opposite_sleeves",  # zh: 双手交叉伸进袖子里（含"手交"子串）
    "fellatio_gesture",
    "handjob_gesture",
    "penis_shadow",
})

# Layer 2: 经 danbooru_zh_dict.json 核验的五大类确定性 R18 精确标签
R18_EXACT_TAGS: frozenset[str] = frozenset({
    # 1. 暴露生殖器与解剖特征
    "penis", "large_penis", "huge_penis", "small_penis", "girthy_penis", "veiny_penis",
    "dark_penis", "erection", "half-erect", "flaccid", "foreskin", "phimosis",
    "animal_penis", "dog_penis", "horse_penis", "knotted_penis", "disembodied_penis",
    "invisible_penis", "penis_out", "penis_peek", "penis_grab", "penis_on_face",
    "penis_on_ass", "penis_over_eyes", "penis_to_breast", "penis_in_panties",
    "penis_awe", "looking_at_penis", "penis_size_difference", "penises_touching",
    "surrounded_by_penises", "twitching_penis", "tucked_penis", "testicles",
    "large_testicles", "huge_testicles", "caressing_testicles", "testicle_grab",
    "testicle_sucking", "pussy", "pussy_peek", "partially_visible_vulva",
    "spread_pussy", "clitoris", "erect_clitoris", "clitoral_hood",
    "clitoral_stimulation", "clitoris_piercing", "pussy_piercing", "fat_mons",
    "anus", "anus_peek", "spread_anus", "puckered_anus", "perineum", "urethra",
    "cervix", "uterus", "ovum", "pubic_hair", "female_pubic_hair", "male_pubic_hair",
    "black_pubic_hair", "blonde_pubic_hair", "white_pubic_hair", "colored_pubic_hair",
    "mismatched_pubic_hair", "excessive_pubic_hair", "sparse_pubic_hair",
    "stray_pubic_hair", "pubic_hair_peek", "pubic_stubble", "pubic_tattoo",
    "anal_hair", "crotchless", "crotchless_panties", "crotchless_pantyhose", "bottomless",
    # 2. 暴露乳头、乳晕与乳房
    "nipples", "huge_nipples", "small_nipples", "dark_nipples", "puffy_nipples",
    "inverted_nipples", "colored_nipples", "nipple_slip", "nipple_tweak",
    "nipple_pull", "nipple_stimulation", "nipple_rings", "nipple_bar", "nipple_chain",
    "nipple_clamps", "nipple_piercing", "nipple_jewelry", "nipple_cutout",
    "nippleless_clothes", "tweaking_own_nipple", "licking_nipple",
    "vibrator_on_nipple", "nipple-to-nipple", "areola_slip", "large_areolae",
    "dark_areolae", "light_areolae", "breasts_out", "one_breast_out", "breast_slip",
    "cupless_bra", "breastless_clothes",
    # 3. 明确裸露与成人向打码/分级
    "nude", "completely_nude", "clothed_female_nude_female", "clothed_female_nude_male",
    "clothed_male_nude_female", "clothed_male_nude_male", "nudist",
    "naked_apron", "naked_bandage", "naked_cape", "naked_cloak", "naked_coat",
    "naked_hoodie", "naked_jacket", "naked_kimono", "naked_overalls", "naked_ribbon",
    "naked_scarf", "naked_sheet", "naked_shirt", "naked_sweater", "naked_tabard",
    "naked_towel", "nearly_naked_apron", "public_nudity", "exhibitionism", "flashing",
    "public_indecency", "uncensored", "mosaic_censoring", "bar_censor", "light_censor",
    "steam_censor", "soap_censor", "heart_censor", "blur_censor", "blank_censor",
    "novelty_censor", "pointless_censoring", "transparent_censoring",
    "censored_nipples", "censored", "explicit", "r-18", "r18", "nsfw",
    # 4. 明确性行为、体位、高潮与侵犯类
    "sex", "clothed_sex", "after_sex", "happy_sex", "emotionless_sex", "rough_sex",
    "standing_sex", "stealth_sex", "group_sex", "tentacle_sex", "thigh_sex",
    "armpit_sex", "vaginal", "after_vaginal", "imminent_vaginal", "anal", "after_anal",
    "imminent_anal", "anal_fingering", "anal_object_insertion",
    "vaginal_object_insertion", "object_insertion", "shared_object_insertion",
    "large_insertion", "double_penetration", "triple_penetration", "deep_penetration",
    "guided_penetration", "imminent_penetration", "urethral_insertion", "missionary",
    "doggystyle", "sex_from_behind", "prone_bone", "cowgirl_position",
    "reverse_cowgirl_position", "squatting_cowgirl_position", "upright_straddle",
    "reverse_upright_straddle", "mating_press", "suspended_congress",
    "reverse_suspended_congress", "spitroast", "69", "shimaidon_(sex)", "x-ray",
    "cross-section", "gaping", "defloration", "impregnation", "fertilization",
    "fucked_silly", "wakamezake", "glory_wall", "dilation_tape", "public_use",
    "full-package_futanari", "futa_on_male", "futa_with_futa", "oral", "fellatio",
    "after_fellatio", "cooperative_fellatio", "imminent_fellatio", "simulated_fellatio",
    "deepthroat", "irrumatio", "cunnilingus", "anilingus", "licking_penis",
    "kissing_penis", "paizuri", "after_paizuri", "cooperative_paizuri",
    "paizuri_under_clothes", "perpendicular_paizuri", "straddling_paizuri",
    "paizuri_invitation", "handjob", "double_handjob", "two-handed_handjob",
    "gloved_handjob", "nursing_handjob", "reach-around", "footjob",
    "two-footed_footjob", "buttjob", "hairjob", "glansjob", "frottage", "tribadism",
    "breast_sucking", "masturbation", "female_masturbation", "male_masturbation",
    "futanari_masturbation", "clothed_masturbation", "masturbation_through_clothes",
    "after_masturbation", "mutual_masturbation", "crotch_rub", "table_humping",
    "fingering", "fingering_through_clothes", "fingering_through_panties", "rape",
    "after_rape", "imminent_rape", "gangbang", "sleep_molestation", "molestation",
    "chikan", "bestiality", "pokephilia", "orgasm", "female_orgasm", "forced_orgasm",
    "ahegao", "peeing", "peeing_self",
    # 5. 明确体液与成人道具
    "cum", "cumdrip", "cum_in_pussy", "cum_in_ass", "cum_in_mouth", "cum_in_clothes",
    "cum_in_container", "cum_in_nose", "cum_inflation", "cum_on_ass", "cum_on_body",
    "cum_on_breasts", "cum_on_clothes", "cum_on_eyewear", "cum_on_feet", "cum_on_hair",
    "cum_on_hands", "cum_on_legs", "cum_on_male", "cum_on_pectorals", "cum_on_penis",
    "cum_on_pussy", "cum_on_self", "cum_on_stomach", "cum_on_tongue", "cum_overflow",
    "cum_pool", "cum_string", "excessive_cum", "projectile_cum", "bukkake", "facial",
    "gokkun", "internal_cumshot", "ejaculation", "after_ejaculation",
    "ejaculating_while_penetrated", "handsfree_ejaculation", "female_ejaculation",
    "precum", "precum_drip", "sperm_cell", "pussy_juice",
    "pussy_juice_drip_through_clothes", "pussy_juice_puddle", "pussy_juice_stain",
    "pussy_juice_trail", "anal_fluid", "breast_milk", "lactation",
    "lactation_through_clothes", "projectile_lactation", "pee", "dildo", "double_dildo",
    "huge_dildo", "dildo_riding", "vibrator", "egg_vibrator",
    "remote_control_vibrator", "vibrator_cord", "vibrator_in_thighhighs",
    "vibrator_under_clothes", "vibrator_under_panties", "hitachi_magic_wand",
    "butt_plug", "anal_beads", "anal_tail", "strap-on", "artificial_vagina", "sex_toy",
    "holding_sex_toy", "sex_machine", "milking_machine", "used_condom",
    "used_condom_on_penis", "condom_on_penis",
})

# Layer 3: 按词边界切分的英文 R18 词元（绝不对短词根做裸子串匹配）
R18_EN_TOKENS: frozenset[str] = frozenset({
    "nude", "naked", "nudist", "penis", "penises", "testicle", "testicles", "pussy",
    "vulva", "clitoris", "clitoral", "anus", "pubic", "nipple", "nipples", "areola",
    "areolae", "crotchless", "fellatio", "cunnilingus", "anilingus", "paizuri",
    "handjob", "footjob", "buttjob", "hairjob", "glansjob", "masturbation", "bukkake",
    "ejaculation", "ejaculating", "precum", "dildo", "vibrator", "ahegao", "lactation",
    "gangbang", "bestiality", "cum", "cumdrip",
})

# Layer 3: 无歧义中文 R18 子串（仅在 EN 标签未命中 Layer 1 排除表时生效）
R18_ZH_SUBSTRINGS: tuple[str, ...] = (
    "全裸", "裸体", "无修正", "性交", "口交", "乳交", "足交", "手交",
    "自慰", "射精", "潮吹", "阴茎", "阴户", "阴蒂", "肛交", "马赛克遮挡", "阿黑颜",
)


@dataclass(frozen=True)
class RatingDecision:
    """单张图片的内容分级判定结果。"""

    rating_level: str | None  # "all_ages" | "r15" | "r18" | None
    fused_probs: dict[str, float]
    sources_used: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rating_level": self.rating_level,
            "fused_probs": {k: round(float(v), 6) for k, v in self.fused_probs.items()},
            "sources_used": list(self.sources_used),
        }


def _clean_probs(raw: Mapping[str, Any] | None) -> dict[str, float] | None:
    if not raw or not isinstance(raw, Mapping):
        return None
    cleaned: dict[str, float] = {}
    has_signal = False
    for cls in RATING_CLASSES:
        if cls in raw and raw[cls] is not None:
            val = float(raw[cls])
            if val == val:  # 非 NaN
                clamped = max(0.0, min(1.0, val))
                cleaned[cls] = clamped
                has_signal = True
            else:
                cleaned[cls] = 0.0
        else:
            cleaned[cls] = 0.0
    return cleaned if has_signal else None


def map_rating_class_to_level(rating_class: str, *, questionable_as_r18: bool = False) -> str:
    """将四类模型评分映射到 PhanesDB 分级枚举（questionable 可配置归属 r15/r18）。"""
    cls = str(rating_class or "").strip().lower()
    if cls == "explicit":
        return "r18"
    if cls == "questionable":
        return "r18" if questionable_as_r18 else "r15"
    if cls == "sensitive":
        return "r15"
    return "all_ages"


def _normalize_tag_thresholds(tag_thresholds: Mapping[str, Any] | None) -> dict[str, float] | None:
    if tag_thresholds is None or not isinstance(tag_thresholds, Mapping):
        return None
    norm: dict[str, float] = {}
    for k, v in tag_thresholds.items():
        if v is None or isinstance(v, bool):
            continue
        try:
            fv = float(v)
            if fv == fv:
                norm[str(k or "").strip().lower()] = fv
        except (TypeError, ValueError):
            continue
    return norm


def _tag_passes_threshold(score: Any, namespace: str, norm_thresholds: dict[str, float] | None) -> bool:
    if norm_thresholds is None or score is None:
        return True
    if isinstance(score, bool):
        return False
    try:
        val = float(score)
    except (TypeError, ValueError):
        return False
    if val != val:
        return False
    if namespace in norm_thresholds:
        th = norm_thresholds[namespace]
    elif namespace == "character":
        th = _DEFAULT_TAG_THRESHOLDS["character"]
    else:
        th = norm_thresholds.get("general", _DEFAULT_TAG_THRESHOLDS["general"])
    return val >= th


def _zh_hits_r18(text: str) -> bool:
    return bool(text) and any(sub in text for sub in R18_ZH_SUBSTRINGS)


def has_r18_tag(
    tags: Iterable[Any] | None,
    *,
    tag_thresholds: Mapping[str, Any] | None = None,
    tag_zh_resolver: Callable[[str, str], str] | None = None,
) -> bool:
    """按三层规则（显式排除 → 精确表 → 词边界英文词元与中文无歧义子串）检测 R18 标签。"""
    if not tags or isinstance(tags, (str, bytes)):
        return False
    norm_thresholds = _normalize_tag_thresholds(tag_thresholds)
    resolver = tag_zh_resolver if callable(tag_zh_resolver) else None
    try:
        items = list(tags)
    except TypeError:
        return False

    for tag in items:
        if not isinstance(tag, Mapping):
            continue
        raw_name = tag.get("name")
        if raw_name is None:
            raw_name = tag.get("tag_name")
        if not isinstance(raw_name, str):
            continue
        name = raw_name.strip()
        if not name:
            continue
        namespace = str(tag.get("namespace") or "general").strip().lower() or "general"
        if not _tag_passes_threshold(tag.get("score"), namespace, norm_thresholds):
            continue

        en_lower = name.lower()
        en_key = _SPACE_RUN_RE.sub("_", en_lower)

        # Layer 1: 显式排除（绝对优先，阻止后续层及中文子串覆盖）
        if en_key in R18_EXCLUDED_TAGS:
            continue
        # Layer 2: 确定性 R18 精确匹配
        if en_key in R18_EXACT_TAGS:
            return True
        # Layer 3a: 词边界英文词元匹配
        if any(tok in R18_EN_TOKENS for tok in _R18_TOKEN_SPLIT_RE.split(en_lower)):
            return True
        # Layer 3b: 无歧义中文子串匹配
        zh = str(tag.get("translated_name") or "").strip()
        if _zh_hits_r18(zh):
            return True
        if resolver is not None:
            try:
                resolved = str(resolver(name, namespace) or "").strip()
            except Exception:
                resolved = ""
            if _zh_hits_r18(resolved):
                return True
    return False


def has_nudity_r18_tag(
    tags: Iterable[Any] | None,
    *,
    tag_thresholds: Mapping[str, Any] | None = None,
    tag_zh_resolver: Callable[[str, str], str] | None = None,
) -> bool:
    """向后兼容入口：委托给 has_r18_tag（单一真相源）。"""
    return has_r18_tag(tags, tag_thresholds=tag_thresholds, tag_zh_resolver=tag_zh_resolver)


def apply_nudity_r18_override(
    rating_level: str,
    tags: Iterable[Any] | None,
    *,
    tag_thresholds: Mapping[str, Any] | None = None,
    tag_zh_resolver: Callable[[str, str], str] | None = None,
) -> str:
    """当分级低于 r18 且存在命中 R18 标签规则的标签时提升至 r18；绝不降级 r18/r18g。"""
    lv = str(rating_level or "").strip().lower()
    if RATING_SEVERITY.get(lv, -1) >= RATING_SEVERITY["r18"]:
        return rating_level
    if has_r18_tag(tags, tag_thresholds=tag_thresholds, tag_zh_resolver=tag_zh_resolver):
        return "r18"
    return rating_level


def decide_rating(
    wd_probs: Mapping[str, Any] | None = None,
    *,
    questionable_as_r18: bool = False,
    tags: Iterable[Any] | None = None,
    tag_thresholds: Mapping[str, Any] | None = None,
    tag_zh_resolver: Callable[[str, str], str] | None = None,
) -> RatingDecision:
    """基于 WD14 四类概率判定分级，并按可选标签阈值规则执行裸露 -> r18 升档。"""
    cleaned = _clean_probs(wd_probs)
    if cleaned is None:
        if (
            tags is not None
            and apply_nudity_r18_override(
                "",
                tags,
                tag_thresholds=tag_thresholds,
                tag_zh_resolver=tag_zh_resolver,
            )
            == "r18"
        ):
            return RatingDecision(
                rating_level="r18",
                fused_probs={},
                sources_used=("nudity_tag",),
            )
        return RatingDecision(
            rating_level=None,
            fused_probs={},
            sources_used=(),
        )

    # 同分时按更严格级别打破平局（explicit > questionable > sensitive > general）
    tie_order = {"general": 0, "sensitive": 1, "questionable": 2, "explicit": 3}
    top_class = max(RATING_CLASSES, key=lambda c: (cleaned[c], tie_order[c]))
    level = map_rating_class_to_level(top_class, questionable_as_r18=questionable_as_r18)
    if tags is not None:
        level = apply_nudity_r18_override(
            level,
            tags,
            tag_thresholds=tag_thresholds,
            tag_zh_resolver=tag_zh_resolver,
        )
    return RatingDecision(
        rating_level=level,
        fused_probs=cleaned,
        sources_used=("wd14",),
    )
