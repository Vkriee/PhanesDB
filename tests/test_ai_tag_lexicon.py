# @role: AI 标签词典惰性加载、嵌套分类解析与 tag_dict 回退离线单测
"""AI 标签词典 (`AiTagLexicon`)、嵌套分类解析与 `tag_dict` 回退离线单测。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from core.nl_search.vocab import _default_vocab_json_paths, load_structured_tag_categories
from core.tag_dict import TagTranslationDictionary
from core.tag_lexicon import (
    DEFAULT_AI_TAGS_ASSETS_DIR,
    UNCLASSIFIED_CATEGORY_ORDER,
    AiTagLexicon,
)


class TestAiTagLexicon(unittest.TestCase):
    def test_lazy_loading_and_thread_safety(self) -> None:
        lex = AiTagLexicon()
        self.assertFalse(lex.is_loaded)

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(lex.lookup_tag, "hatsune_miku") for _ in range(12)]
            results = [f.result() for f in futs]

        self.assertTrue(lex.is_loaded)
        for res in results:
            self.assertEqual(res.get("name"), "hatsune_miku")
            self.assertEqual(res.get("zh"), "初音未来")

    def test_category_levels_and_space_underscore_compat(self) -> None:
        lex = AiTagLexicon()

        miku = lex.lookup_tag("hatsune_miku")
        self.assertEqual(miku["category"], "character")
        self.assertEqual(miku["zh_category"], "角色")
        self.assertEqual(miku["subcategory"], "vocaloid_and_synths")
        self.assertEqual(miku["zh_subcategory"], "VOCALOID与语音合成角色")
        self.assertEqual(miku["zh"], "初音未来")
        self.assertGreater(miku["count"], 0)
        self.assertTrue(miku["note"])
        self.assertEqual(miku["category_order"], 0)

        # 空格、下划线、前导 # 与大小写互容
        self.assertEqual(lex.lookup_tag("hatsune miku"), miku)
        self.assertEqual(lex.lookup_tag("#Hatsune Miku"), miku)

        girl = lex.lookup_tag("1girl")
        self.assertEqual(girl["category"], "count")
        self.assertEqual(girl["zh_category"], "人数与主体")
        self.assertEqual(girl["subcategory"], "")
        self.assertEqual(girl["zh_subcategory"], "")
        self.assertEqual(girl["zh"], "一个女孩")
        self.assertEqual(lex.lookup_tag("no_such_tag_xyz_999"), {})

    def test_enrich_ai_tag_returns_new_dict_and_handles_unknown(self) -> None:
        lex = AiTagLexicon()
        raw = {"name": "hatsune miku", "score": 0.91, "namespace": "character"}
        enriched = lex.enrich_ai_tag(raw)

        self.assertIsNot(enriched, raw)
        self.assertNotIn("ai_category", raw)
        self.assertEqual(enriched["score"], 0.91)
        self.assertEqual(enriched["translated_name"], "初音未来")
        self.assertEqual(enriched["ai_category"], "character")
        self.assertEqual(enriched["ai_zh_category"], "角色")
        self.assertEqual(enriched["ai_subcategory"], "vocaloid_and_synths")
        self.assertEqual(enriched["ai_zh_subcategory"], "VOCALOID与语音合成角色")
        self.assertEqual(enriched["ai_category_order"], 0)
        self.assertTrue(enriched["note"])

        unknown_raw = {"name": "totally_custom_tag", "translated_name": "保留译名", "score": 0.5}
        unknown_enriched = lex.enrich_ai_tag(unknown_raw)
        self.assertIsNot(unknown_enriched, unknown_raw)
        self.assertEqual(unknown_enriched["translated_name"], "保留译名")
        self.assertEqual(unknown_enriched["ai_category"], "")
        self.assertEqual(unknown_enriched["ai_zh_category"], "")
        self.assertEqual(unknown_enriched["ai_subcategory"], "")
        self.assertEqual(unknown_enriched["ai_zh_subcategory"], "")
        self.assertEqual(unknown_enriched["ai_category_order"], UNCLASSIFIED_CATEGORY_ORDER)
        self.assertEqual(unknown_enriched["note"], "")

    def test_expand_zh_to_en_and_limit(self) -> None:
        lex = AiTagLexicon()
        hits = lex.expand_zh_to_en("葱娘")
        self.assertIn("hatsune_miku", hits)

        miku_zh = lex.expand_zh_to_en("初音未来", limit=1)
        self.assertEqual(len(miku_zh), 1)
        self.assertEqual(miku_zh[0], "hatsune_miku")

        self.assertEqual(lex.expand_zh_to_en(""), [])
        self.assertEqual(lex.expand_zh_to_en("葱娘", limit=0), [])

    def test_fallback_category_and_order_from_categories_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "tag_categories.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "alpha": ["only_in_cat_a"],
                        "character": {
                            "sub_one": ["only_in_sub_one"],
                            "sub_two": ["only_in_sub_two"],
                        },
                    },
                    fh,
                    ensure_ascii=False,
                )
            with open(os.path.join(tmp, "danbooru_zh_dict.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "known_char": {
                            "category": "character:sub_one",
                            "zh_category": "角色:子组一",
                            "zh": "已知角色",
                            "count": 10,
                            "note": "测试",
                        }
                    },
                    fh,
                    ensure_ascii=False,
                )
            lex = AiTagLexicon(assets_dir=tmp)
            a_meta = lex.lookup_tag("only_in_cat_a")
            self.assertEqual(a_meta["category"], "alpha")
            self.assertEqual(a_meta["subcategory"], "")
            self.assertEqual(a_meta["category_order"], 0)

            sub_meta = lex.lookup_tag("only_in_sub_two")
            self.assertEqual(sub_meta["category"], "character")
            self.assertEqual(sub_meta["subcategory"], "sub_two")
            self.assertEqual(sub_meta["zh_category"], "角色")
            self.assertEqual(sub_meta["category_order"], 1)
            self.assertEqual(lex.get_subcategory_order("character", "sub_one"), 0)
            self.assertEqual(lex.get_subcategory_order("character", "sub_two"), 1)

    def test_fault_tolerance_missing_empty_and_corrupt_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 不存在的目录
            missing = AiTagLexicon(assets_dir=os.path.join(tmp, "does_not_exist"))
            self.assertEqual(missing.lookup_tag("hatsune_miku"), {})
            self.assertEqual(missing.expand_zh_to_en("葱娘"), [])
            self.assertTrue(missing.is_loaded)

            # 空目录
            empty_dir = os.path.join(tmp, "empty")
            os.makedirs(empty_dir, exist_ok=True)
            empty = AiTagLexicon(assets_dir=empty_dir)
            self.assertEqual(empty.lookup_tag("1girl"), {})
            self.assertEqual(empty.expand_zh_to_en("长发"), [])

            # 损坏 JSON 与非 dict 根对象
            corrupt_dir = os.path.join(tmp, "corrupt")
            os.makedirs(corrupt_dir, exist_ok=True)
            with open(os.path.join(corrupt_dir, "danbooru_zh_dict.json"), "w", encoding="utf-8") as fh:
                fh.write("{invalid json")
            with open(os.path.join(corrupt_dir, "tag_categories.json"), "w", encoding="utf-8") as fh:
                fh.write('["not", "a", "dict"]')
            with open(os.path.join(corrupt_dir, "zh_index.json"), "w", encoding="utf-8") as fh:
                fh.write("{broken")

            corrupt = AiTagLexicon(assets_dir=corrupt_dir)
            self.assertEqual(corrupt.lookup_tag("hatsune_miku"), {})
            self.assertEqual(corrupt.expand_zh_to_en("葱娘"), [])
            self.assertEqual(corrupt.enrich_ai_tag({"name": "1girl"})["ai_category_order"], UNCLASSIFIED_CATEGORY_ORDER)

    def test_vocab_parses_nested_tag_categories_without_leaking_keys(self) -> None:
        paths = _default_vocab_json_paths()
        expected = os.path.join(DEFAULT_AI_TAGS_ASSETS_DIR, "tag_categories.json")
        self.assertEqual(os.path.normcase(os.path.abspath(paths[0])), os.path.normcase(os.path.abspath(expected)))

        parsed = load_structured_tag_categories(expected)
        self.assertIn("hatsune_miku", parsed)
        self.assertEqual(parsed["hatsune_miku"][1], "character:vocaloid_and_synths")
        self.assertIn("thighhighs", parsed)
        self.assertEqual(parsed["thighhighs"][1], "clothing:legwear_and_footwear")
        self.assertIn("1girl", parsed)
        self.assertEqual(parsed["1girl"][1], "count")

        # 一级与二级分类键均绝不混入标签集合
        for forbidden_key in (
            "character",
            "vocaloid_and_synths",
            "clothing",
            "legwear_and_footwear",
            "touhou",
        ):
            self.assertNotIn(forbidden_key, parsed)

    def test_tag_dict_zh_expansion_and_translation_fallback_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dict_path = os.path.join(tmp, "tag_translations.json")
            with open(dict_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "version": 1,
                        "updated_at": 1,
                        "entries": {
                            "hatsune_miku": {"zh": "本地初音"},
                        },
                    },
                    fh,
                    ensure_ascii=False,
                )

            tdict = TagTranslationDictionary(file_path=dict_path, hunter_lexicon_path=None)

            # 中文查询触发 AI 词典反向扩展
            expanded = tdict.expand_search_terms("葱娘")
            self.assertIn("hatsune_miku", expanded)
            self.assertIn("hatsune miku", expanded)

            # 纯 ASCII 查询不调用 AI 词典扩展
            with patch("core.tag_lexicon.AiTagLexicon.expand_zh_to_en") as mock_expand:
                tdict.expand_search_terms("hatsune_miku")
                mock_expand.assert_not_called()

            # 原词典优先级高于 danbooru_zh_dict
            self.assertEqual(tdict.format_translated_name("hatsune_miku"), "本地初音")

            # 未命中原词典且无传入译名时回退到 danbooru_zh_dict.zh
            self.assertEqual(tdict.format_translated_name("1girl"), "一个女孩")
            self.assertEqual(tdict.format_translated_name("long hair"), "长发")

            # 调用方已提供译名时不覆盖
            self.assertEqual(tdict.format_translated_name("1girl", "自定义译名"), "自定义译名")


if __name__ == "__main__":
    unittest.main()
