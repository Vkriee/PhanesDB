# @role: 基于 WD14 四类概率与裸露标签规则的内容分级单测
"""基于 WD14 四类概率与裸露标签升档规则的内容分级映射单测。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from core.tag_dict import TagTranslationDictionary, set_default_tag_dict_for_test
from core.tagger.engines.rating import (
    R18_EXACT_TAGS,
    R18_EXCLUDED_TAGS,
    apply_nudity_r18_override,
    decide_rating,
    has_nudity_r18_tag,
    has_r18_tag,
    map_rating_class_to_level,
)


class TestAiRating(unittest.TestCase):
    def test_wd14_rating_mapping_and_tie_breaking(self) -> None:
        dec_all = decide_rating({"general": 0.85, "sensitive": 0.10, "questionable": 0.03, "explicit": 0.02})
        self.assertEqual(dec_all.rating_level, "all_ages")
        self.assertEqual(dec_all.sources_used, ("wd14",))

        dec_r15 = decide_rating({"general": 0.10, "sensitive": 0.80, "questionable": 0.05, "explicit": 0.05})
        self.assertEqual(dec_r15.rating_level, "r15")

        dec_r18 = decide_rating({"general": 0.05, "sensitive": 0.05, "questionable": 0.10, "explicit": 0.80})
        self.assertEqual(dec_r18.rating_level, "r18")

        # 同分按更严格级别打破平局
        dec_tie = decide_rating({"general": 0.5, "sensitive": 0.5, "questionable": 0.0, "explicit": 0.0})
        self.assertEqual(dec_tie.rating_level, "r15")

    def test_missing_or_empty_probs_returns_none(self) -> None:
        dec_none = decide_rating(None)
        self.assertIsNone(dec_none.rating_level)
        self.assertEqual(dec_none.sources_used, ())

        dec_empty = decide_rating({})
        self.assertIsNone(dec_empty.rating_level)

    def test_questionable_configurable_mapping(self) -> None:
        probs = {"general": 0.05, "sensitive": 0.15, "questionable": 0.70, "explicit": 0.10}
        dec_r15 = decide_rating(probs, questionable_as_r18=False)
        dec_r18 = decide_rating(probs, questionable_as_r18=True)
        self.assertEqual(dec_r15.rating_level, "r15")
        self.assertEqual(dec_r18.rating_level, "r18")
        self.assertEqual(map_rating_class_to_level("questionable", questionable_as_r18=True), "r18")
        self.assertEqual(map_rating_class_to_level("questionable", questionable_as_r18=False), "r15")

    def test_nudity_en_triggers_upgrade_below_r18(self) -> None:
        all_ages_probs = {"general": 0.90, "sensitive": 0.05, "questionable": 0.03, "explicit": 0.02}
        r15_probs = {"general": 0.10, "sensitive": 0.80, "questionable": 0.05, "explicit": 0.05}
        for tag_name in ("nude", "completely_nude", "naked_apron", "NUDE"):
            tags = [{"name": tag_name, "namespace": "general", "score": 0.60}]
            self.assertEqual(apply_nudity_r18_override("all_ages", tags), "r18")
            self.assertEqual(apply_nudity_r18_override("r15", tags), "r18")
            self.assertEqual(apply_nudity_r18_override("unrated", tags), "r18")
            self.assertEqual(apply_nudity_r18_override("", tags), "r18")
            self.assertEqual(decide_rating(all_ages_probs, tags=tags).rating_level, "r18")
            self.assertEqual(decide_rating(r15_probs, tags=tags).rating_level, "r18")
            self.assertEqual(decide_rating(None, tags=tags).rating_level, "r18")

    def test_nudity_zh_triggers_upgrade(self) -> None:
        tags_inline_full = [{"name": "custom_tag_a", "namespace": "general", "score": 0.70, "translated_name": "全裸"}]
        tags_inline_body = [{"name": "custom_tag_b", "namespace": "general", "score": 0.70, "translated_name": "裸体彩绘"}]
        self.assertEqual(apply_nudity_r18_override("all_ages", tags_inline_full), "r18")
        self.assertEqual(apply_nudity_r18_override("r15", tags_inline_body), "r18")

        def _resolver(name: str, _ns: str) -> str:
            return {"nudist": "裸体主义者", "bare_skin": "全裸展示"}.get(name, "")

        self.assertEqual(
            apply_nudity_r18_override(
                "all_ages",
                [{"name": "nudist", "namespace": "general", "score": 0.50}],
                tag_zh_resolver=_resolver,
            ),
            "r18",
        )
        self.assertEqual(
            apply_nudity_r18_override(
                "r15",
                [{"name": "bare_skin", "namespace": "general", "score": 0.50}],
                tag_zh_resolver=_resolver,
            ),
            "r18",
        )

    def test_nudity_override_never_downgrades_r18_or_r18g(self) -> None:
        empty_tags = [{"name": "1girl", "namespace": "general", "score": 0.99}]
        nude_tags = [{"name": "nude", "namespace": "general", "score": 0.99}]
        self.assertEqual(apply_nudity_r18_override("r18", empty_tags), "r18")
        self.assertEqual(apply_nudity_r18_override("r18g", empty_tags), "r18g")
        self.assertEqual(apply_nudity_r18_override("r18g", nude_tags), "r18g")
        self.assertEqual(apply_nudity_r18_override("R18G", nude_tags), "R18G")

    def test_nudity_threshold_gating_and_negative_cases(self) -> None:
        thresholds = {"general": 0.45, "character": 0.85}
        low_tag = [{"name": "nude", "namespace": "general", "score": 0.40}]
        edge_tag = [{"name": "nude", "namespace": "general", "score": 0.45}]
        char_low = [{"name": "naked_hero", "namespace": "character", "score": 0.80}]
        char_pass = [{"name": "naked_hero", "namespace": "character", "score": 0.85}]
        no_score = [{"name": "nude", "namespace": "general"}]

        self.assertFalse(has_nudity_r18_tag(low_tag, tag_thresholds=thresholds))
        self.assertTrue(has_nudity_r18_tag(edge_tag, tag_thresholds=thresholds))
        self.assertFalse(has_nudity_r18_tag(char_low, tag_thresholds=thresholds))
        self.assertTrue(has_nudity_r18_tag(char_pass, tag_thresholds=thresholds))
        self.assertTrue(has_nudity_r18_tag(no_score, tag_thresholds=thresholds))

        all_ages_probs = {"general": 0.88, "sensitive": 0.08, "questionable": 0.02, "explicit": 0.02}
        r15_probs = {"general": 0.15, "sensitive": 0.75, "questionable": 0.05, "explicit": 0.05}
        safe_tags = [
            {"name": "1girl", "namespace": "general", "score": 0.99},
            {"name": "swimsuit", "namespace": "general", "score": 0.85},
        ]
        self.assertEqual(decide_rating(all_ages_probs, tags=safe_tags, tag_thresholds=thresholds).rating_level, "all_ages")
        self.assertEqual(decide_rating(r15_probs, tags=safe_tags, tag_thresholds=thresholds).rating_level, "r15")
        self.assertEqual(decide_rating(all_ages_probs, tags=low_tag, tag_thresholds=thresholds).rating_level, "all_ages")
        self.assertEqual(decide_rating(all_ages_probs, tags=edge_tag, tag_thresholds=thresholds).rating_level, "r18")

    def test_nudity_fault_injection_resilience(self) -> None:
        def _broken_resolver(_name: str, _ns: str) -> str:
            raise RuntimeError("dict boom")

        mixed_tags = [
            None,
            123,
            "nude",
            {},
            {"name": "", "score": 0.9},
            {"name": 456, "score": 0.9},
            {"name": "nude", "score": "bad_score"},
            {"name": "nude", "score": float("nan")},
            {"name": "nude", "score": True},
            {"name": "1girl", "namespace": "general", "score": 0.95},
            {"name": "naked", "namespace": "general", "score": 0.60},
        ]
        self.assertTrue(
            has_nudity_r18_tag(
                mixed_tags,
                tag_thresholds={"general": 0.45, "character": 0.85},
                tag_zh_resolver=_broken_resolver,
            )
        )
        self.assertFalse(
            has_nudity_r18_tag(
                [{"name": "1girl", "namespace": "general", "score": 0.95}],
                tag_thresholds={"general": 0.45, "character": 0.85},
                tag_zh_resolver=_broken_resolver,
            )
        )

    def test_nudity_real_lexicon_integration_nudist(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            empty_dict_path = os.path.join(tmpdir, "empty_tag_translations.json")
            temp_dict = TagTranslationDictionary(file_path=empty_dict_path, hunter_lexicon_path=None)
            prev = set_default_tag_dict_for_test(temp_dict)
            try:
                zh_text = temp_dict.format_translated_name("nudist")
                self.assertIn("裸体", zh_text)
                dec = decide_rating(
                    {"general": 0.90, "sensitive": 0.05, "questionable": 0.03, "explicit": 0.02},
                    tags=[{"name": "nudist", "namespace": "general", "score": 0.70}],
                    tag_thresholds={"general": 0.45, "character": 0.85},
                    tag_zh_resolver=lambda name, _ns="": temp_dict.format_translated_name(name),
                )
                self.assertEqual(dec.rating_level, "r18")
            finally:
                set_default_tag_dict_for_test(prev)

    def test_r18_sets_disjoint_and_layer1_wins_over_zh_and_tokens(self) -> None:
        self.assertEqual(R18_EXACT_TAGS & R18_EXCLUDED_TAGS, frozenset())

        def _aggressive_zh(_name: str, _ns: str) -> str:
            return "全裸 裸体 阴茎 阴蒂 乳交 手交"

        for excluded in (
            "no_nipples",
            "covered_nipples",
            "covered_penis",
            "covered_clitoris",
            "covered_testicles",
            "nude_cover",
            "bandaids_on_nipples",
            "tape_on_nipples",
            "bandaid_on_pussy",
            "hands_in_opposite_sleeves",
            "fellatio_gesture",
            "handjob_gesture",
            "penis_shadow",
        ):
            tag = [{"name": excluded, "namespace": "general", "score": 0.99, "translated_name": "全裸 裸体"}]
            self.assertFalse(
                has_r18_tag(tag, tag_zh_resolver=_aggressive_zh),
                f"Layer 1 exclusion failed for {excluded}",
            )
            self.assertFalse(has_nudity_r18_tag(tag, tag_zh_resolver=_aggressive_zh))

    def test_r18_full_dict_audit_and_five_categories(self) -> None:
        dict_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "core",
            "assets",
            "ai_tags",
            "danbooru_zh_dict.json",
        )
        with open(dict_path, "r", encoding="utf-8") as f:
            zh_dict = json.load(f)
        self.assertGreaterEqual(len(zh_dict), 10000)

        # 五大类确定性 R18 标签（含空格归一化）
        definite_r18 = (
            # 1. 生殖器与解剖
            "penis", "large penis", "testicles", "pussy", "spread_pussy", "clitoris", "anus", "pubic_hair", "crotchless_panties", "bottomless",
            # 2. 乳头、乳晕与暴露乳房
            "nipples", "nipple_slip", "areola_slip", "breasts_out", "one_breast_out", "cupless_bra",
            # 3. 明确裸露与成人打码
            "nude", "completely nude", "naked_apron", "nearly_naked_apron", "nudist", "uncensored", "mosaic_censoring", "bar_censor", "explicit", "r-18", "nsfw",
            # 4. 明确性行为/体位/高潮
            "sex", "vaginal", "anal", "missionary", "doggystyle", "cowgirl_position", "fellatio", "cunnilingus", "paizuri", "handjob", "footjob", "masturbation", "rape", "gangbang", "bestiality", "orgasm", "ahegao", "peeing",
            # 5. 体液与成人道具
            "cum", "cumdrip", "bukkake", "ejaculation", "precum", "pussy_juice", "lactation", "dildo", "vibrator", "butt_plug", "strap-on", "sex_toy", "used_condom",
        )
        all_ages = {"general": 0.90, "sensitive": 0.05, "questionable": 0.03, "explicit": 0.02}
        for name in definite_r18:
            entry = zh_dict.get(name.replace(" ", "_"), {})
            tags = [{"name": name, "namespace": "general", "score": 0.70, "translated_name": entry.get("zh", "")}]
            self.assertTrue(has_r18_tag(tags), f"Expected R18 for {name}")
            self.assertEqual(decide_rating(all_ages, tags=tags).rating_level, "r18", f"Expected upgrade for {name}")
            self.assertEqual(decide_rating({"general": 0.0, "sensitive": 0.0, "questionable": 0.0, "explicit": 1.0}, tags=tags).rating_level, "r18")

        # 典型误报陷阱（含全量词典中的 zh 文案）
        false_positive_traps = (
            "cucumber", "cumulonimbus_cloud", "coral", "floral_background", "grapes",
            "skyscraper", "janus_(kancolle)", "analog_clock", "mixed-sex_bathing",
            "sextuplets", "competition_swimsuit", "petite", "swimsuit", "bikini",
            "lingerie", "underwear", "panties", "cleavage", "sideboob", "underboob",
            "topless", "topless_male", "pasties", "hair_censor", "no_nipples",
            "covered_nipples", "censored_text", "identity_censor", "bondage", "yuri",
            "yaoi", "futanari", "nude_cover", "hands_in_opposite_sleeves",
            "bandaids_on_nipples", "tape_on_nipples", "bandaid_on_pussy",
            "fellatio_gesture", "handjob_gesture", "penis_shadow",
            "erection_under_clothes", "bare_pectorals", "bare_shoulders",
            "bare_legs", "bare_back", "bare_hips", "barefoot",
        )
        for name in false_positive_traps:
            entry = zh_dict.get(name, {})
            tags = [{"name": name, "namespace": "general", "score": 0.99, "translated_name": entry.get("zh", "")}]
            self.assertFalse(has_r18_tag(tags), f"False positive R18 for {name} (zh={entry.get('zh', '')})")
            self.assertEqual(decide_rating(all_ages, tags=tags).rating_level, "all_ages")

        # 全量扫描 10,861 条词典：确认 Layer 3 额外命中集合严格收敛且无良性误报
        extra_layer3 = set()
        for tag_name, meta in zh_dict.items():
            if tag_name in R18_EXACT_TAGS:
                continue
            tags = [{"name": tag_name, "namespace": "general", "score": 0.99, "translated_name": meta.get("zh", "")}]
            if has_r18_tag(tags):
                extra_layer3.add(tag_name)
        self.assertEqual(
            extra_layer3,
            {"implied_fellatio", "implied_masturbation", "spread_pussy_under_clothes"},
        )

        # decide_rating 绝不降级 r18 / r18g
        self.assertEqual(apply_nudity_r18_override("r18g", [{"name": "cucumber", "score": 0.99}]), "r18g")
        self.assertEqual(apply_nudity_r18_override("r18", [{"name": "cucumber", "score": 0.99}]), "r18")


if __name__ == "__main__":
    unittest.main()
