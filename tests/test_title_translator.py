"""离线测试：标题翻译清洗、原子缓存、故障降级与双插件薄接入。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from core.llm.client import (
    LlmConfig,
    LlmRateLimitError,
    LlmResponse,
    LlmResponseFormatError,
    LlmTransientError,
)
from core.llm.title_translator import (
    contains_japanese,
    strip_doujin_title_affixes,
    translate_and_extract_title,
)


class _FakeClient:
    def __init__(self, *, model: str = "gpt-test", api_key: str = "sk-secret-test-key-1234", side_effect=None, response=None):
        self.config = LlmConfig(
            api_base="http://127.0.0.1:11434/v1",
            api_key=api_key,
            model=model,
            timeout_sec=15.0,
        )
        self.side_effect = side_effect
        self.response = response
        self.calls: list[dict] = []

    async def chat_completion(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        if self.side_effect is not None:
            raise self.side_effect
        return self.response


def _make_response(parsed_json, model: str = "gpt-test") -> LlmResponse:
    raw = json.dumps(parsed_json, ensure_ascii=False)
    return LlmResponse(
        content=raw,
        cleaned_content=raw,
        parsed_json=parsed_json,
        model=model,
        usage={},
        elapsed_ms=12,
    )


class TestTitleAffixCleaner(unittest.TestCase):
    def test_strip_common_affixes_and_preserve_core_and_part(self) -> None:
        cases = [
            (
                "(C103) [HitenKei (Hiten)] 恋する彼女と夏の約束 [中国翻訳] [無修正] [DL版]",
                "恋する彼女と夏の約束",
            ),
            (
                "(COMIC1☆22) (成年コミック) [社团名 (作者名)] 異世界転生記 - 特別編 [个人翻译] [Decensored]",
                "異世界転生記 - 特別編",
            ),
            (
                "(サンクリ2024) [XX字幕组] 夏の日記 (下) [日本語] [デジタル] [WEB] [雑誌掲載]",
                "夏の日記 (下)",
            ),
            (
                "[XX汉化组] 魔法少女の秘密 前編 [机翻] [嵌字] [Uncensored] [120P]",
                "魔法少女の秘密 前編",
            ),
            (
                "(一般コミック) (同人誌) [Circle (Alice)] 星降る夜に Vol.2 [英訳] [骑兵] [无修] [去码] [步兵]",
                "星降る夜に Vol.2",
            ),
            (
                "放課後の約束 無修正 修正済 DL版 中国翻訳 漢化",
                "放課後の約束",
            ),
            (
                "[TestCircle] 学園日記 [XX漢化] [中文]",
                "学園日記",
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(strip_doujin_title_affixes(raw), expected)

    def test_anti_empty_boundary(self) -> None:
        self.assertEqual(strip_doujin_title_affixes(""), "")
        self.assertEqual(strip_doujin_title_affixes("   "), "")
        self.assertEqual(strip_doujin_title_affixes("[社团名 (作者名)]"), "[社团名 (作者名)]")
        self.assertEqual(strip_doujin_title_affixes("(C103)"), "(C103)")

    def test_contains_japanese(self) -> None:
        self.assertTrue(contains_japanese("魔法少女の秘密"))
        self.assertTrue(contains_japanese("デジタル版"))
        self.assertTrue(contains_japanese("異世界転生"))
        self.assertFalse(contains_japanese("纯中文漫画标题"))
        self.assertFalse(contains_japanese("Simple English Title Vol.1"))
        self.assertFalse(contains_japanese(""))


class TestTranslateAndCache(unittest.IsolatedAsyncioTestCase):
    async def test_normal_translation_and_secondary_jp_cleaning(self) -> None:
        fake = _FakeClient(
            response=_make_response(
                {
                    "zh_title": "夏日约定",
                    "original_jp_title": "(C103) [Circle (Author)] 夏の約束 [無修正] [中国翻訳]",
                }
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, "cache.json")
            res = await translate_and_extract_title(
                "(C103) [Circle (Author)] 夏の約束 [無修正] [中国翻訳]",
                None,
                cache_path=cache_path,
                fallback_title="fallback",
                client=fake,
            )
            self.assertEqual(res.title, "夏日约定")
            self.assertEqual(res.jp_tag, "夏の約束")
            self.assertTrue(res.translated)
            self.assertFalse(res.from_cache)
            self.assertEqual(len(fake.calls), 1)
            # 验证原子落盘后无残留 tmp 文件
            self.assertEqual(os.listdir(tmp), ["cache.json"])

            # 二次命中缓存，不再调用 LLM
            res2 = await translate_and_extract_title(
                "(C103) [Circle (Author)] 夏の約束 [無修正] [中国翻訳]",
                None,
                cache_path=cache_path,
                fallback_title="fallback",
                client=fake,
            )
            self.assertEqual(res2.title, "夏日约定")
            self.assertEqual(res2.jp_tag, "夏の約束")
            self.assertTrue(res2.translated)
            self.assertTrue(res2.from_cache)
            self.assertEqual(len(fake.calls), 1)

    async def test_empty_zh_title_falls_back_to_fallback_title(self) -> None:
        fake = _FakeClient(response=_make_response({"zh_title": "  ", "original_jp_title": "夏の約束"}))
        res = await translate_and_extract_title(
            "[Circle] 夏の約束 [DL版]",
            None,
            fallback_title="原始回退标题",
            client=fake,
        )
        self.assertEqual(res.title, "原始回退标题")
        self.assertEqual(res.jp_tag, "夏の約束")
        self.assertTrue(res.translated)

    async def test_bounded_cache_eviction_and_corrupt_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, "cache.json")
            with open(cache_path, "w", encoding="utf-8") as f:
                f.write("{broken json!!!")

            for i in range(4):
                fake = _FakeClient(response=_make_response({"zh_title": f"标题{i}", "original_jp_title": f"タイトル{i}"}))
                res = await translate_and_extract_title(
                    f"[C103] タイトル{i}",
                    None,
                    cache_path=cache_path,
                    client=fake,
                    max_cache_entries=2,
                )
                self.assertTrue(res.translated)
                if i < 3:
                    await asyncio.sleep(0.01)

            with open(cache_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(len(saved["entries"]), 2)
            # 最新的两条（2, 3）应保留
            titles = {v["zh_title"] for v in saved["entries"].values()}
            self.assertEqual(titles, {"标题2", "标题3"})

    async def test_degrade_when_unconfigured_or_empty_override(self) -> None:
        empty_settings = {"plugins_global": {"llm": {"api_base": "", "api_key": "", "model": ""}}}
        with self.assertLogs("core.llm.title_translator", level=logging.WARNING) as cm:
            res = await translate_and_extract_title(
                "(C103) [Circle] 魔法少女の秘密 [中国翻訳]",
                {"api_base": "", "api_key": "", "model": ""},
                fallback_title="Original EN Title",
                settings=empty_settings,
            )
        self.assertFalse(res.translated)
        self.assertFalse(res.from_cache)
        self.assertEqual(res.title, "Original EN Title")
        self.assertEqual(res.jp_tag, "魔法少女の秘密")
        self.assertTrue(any("降级" in msg for msg in cm.output))

    async def test_degrade_for_chinese_title_does_not_emit_false_jp_tag(self) -> None:
        empty_settings = {"plugins_global": {"llm": {"api_base": "", "api_key": "", "model": ""}}}
        res = await translate_and_extract_title(
            "[XX汉化组] 纯中文漫画标题 [中国翻訳] [无修正]",
            None,
            settings=empty_settings,
        )
        self.assertFalse(res.translated)
        self.assertEqual(res.jp_tag, "")

    async def test_degrade_and_redact_secret_on_errors(self) -> None:
        secret = "sk-super-secret-token-99999"
        for err in (
            LlmTransientError(f"timeout with {secret}"),
            LlmRateLimitError(f"rate limit Bearer {secret}"),
            LlmResponseFormatError("invalid json output"),
        ):
            with self.subTest(err=type(err).__name__):
                fake = _FakeClient(api_key=secret, side_effect=err)
                with self.assertLogs("core.llm.title_translator", level=logging.WARNING) as cm:
                    res = await translate_and_extract_title(
                        "[Circle] 夏の記憶 [DL版]",
                        None,
                        fallback_title="Summer Memory",
                        client=fake,
                    )
                self.assertFalse(res.translated)
                self.assertEqual(res.title, "Summer Memory")
                self.assertEqual(res.jp_tag, "夏の記憶")
                joined = "\n".join(cm.output)
                self.assertNotIn(secret, joined)

    async def test_empty_plugin_llm_dict_falls_back_to_global_settings(self) -> None:
        captured: dict = {}

        class _MockAsyncClient:
            def __init__(self, cfg):
                captured["model"] = cfg.model
                captured["api_base"] = cfg.api_base

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def chat_completion(self, messages, **kwargs):
                return _make_response({"zh_title": "全局翻译", "original_jp_title": "テスト"}, model=captured["model"])

        global_settings = {
            "plugins_global": {
                "llm": {
                    "api_base": "http://127.0.0.1:11434/v1",
                    "api_key": "",
                    "model": "qwen-global",
                }
            }
        }
        with patch("core.llm.title_translator.AsyncLlmClient", _MockAsyncClient):
            res = await translate_and_extract_title(
                "[Circle] テスト [DL版]",
                {"api_base": "", "api_key": "", "model": ""},
                settings=global_settings,
            )
        self.assertTrue(res.translated)
        self.assertEqual(captured["model"], "qwen-global")
        self.assertEqual(res.title, "全局翻译")


class TestPluginSchemaAndThinIntegration(unittest.IsolatedAsyncioTestCase):
    def test_plugin_default_config_and_schema(self) -> None:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for pid in ("ehentai", "jmcomic"):
            pdir = os.path.join(root, "plugins", pid)
            with open(os.path.join(pdir, "default_config.json"), "r", encoding="utf-8") as f:
                dcfg = json.load(f)
            with open(os.path.join(pdir, "config_schema.json"), "r", encoding="utf-8") as f:
                schema = json.load(f)

            self.assertIn("translate_title_to_zh", dcfg["crawler"])
            self.assertIs(dcfg["crawler"]["translate_title_to_zh"], False)

            core_page = next(p for p in schema["pages"] if p["id"] == "core")
            switches_sec = next(s for s in core_page["sections"] if s["id"] == "switches")
            field = next(fl for fl in switches_sec["fields"] if fl["key"] == "crawler.translate_title_to_zh")
            self.assertEqual(field["type"], "boolean")
            self.assertEqual(field["label"], "用语言模型翻译成中文")
            self.assertNotIn('"', field["hint"])

    async def test_ehentai_crawl_gallery_translates_once_and_preserves_dir(self) -> None:
        from plugins.ehentai import gallery_downloader as eh_gd
        from plugins.ehentai.favcat_sync import build_gallery_work_record, format_gallery_dir
        from core.llm.title_translator import TranslatedTitleResult

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "eh_lib")
            os.makedirs(lib_dir, exist_ok=True)
            events: list[tuple[str, dict]] = []

            class _FakeEHSpider:
                def __init__(self):
                    self.cfg = {"crawler": {"translate_title_to_zh": True, "use_gp_archive": False}}
                    self.db_path = os.path.join(tmp, "ehentai.db")
                    self.library_path = lib_dir
                    self.base_url = "https://e-hentai.org"
                    self.active_target = ""
                    self.current_page_num = 0
                    self.stats = {"tweets": 0, "tags": 0, "downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0}
                    self._completed_gids = set()

                async def _fetch_html(self, url: str) -> str:
                    return "<html></html>"

                async def _download_single_page(self, gid, pnum, pad_width, viewer_url, abs_gal_dir):
                    os.makedirs(abs_gal_dir, exist_ok=True)
                    fp = os.path.join(abs_gal_dir, f"{pnum:0{pad_width}d}.jpg")
                    with open(fp, "wb") as f:
                        f.write(b"jpeg-bytes")
                    return fp, 10, f"https://img/{pnum}.jpg"

                def _build_gallery_work(self, **kwargs):
                    kwargs.pop("count_stats", None)
                    return build_gallery_work_record(library_path=self.library_path, **kwargs)

            orig_title = "[Circle] Original Title [中国翻訳]"
            orig_jp = "(C103) [Circle] 元のタイトル [中国翻訳]"
            pages = [(i, f"https://e-hentai.org/s/aa{i}/12345-{i}") for i in range(1, 23)]
            mock_tr = AsyncMock(
                return_value=TranslatedTitleResult(
                    title="译后中文名",
                    jp_tag="元のタイトル",
                    translated=True,
                    from_cache=False,
                )
            )
            spider = _FakeEHSpider()
            with patch("plugins.ehentai.gallery_downloader.translate_and_extract_title", mock_tr):
                await eh_gd.crawl_gallery(
                    spider,
                    {"gid": "12345", "url": "https://e-hentai.org/g/12345/abcd/", "favcat": 0, "favcat_name": "Fav"},
                    parse_gallery_page=lambda html, base: {
                        "title": orig_title,
                        "title_jpn": orig_jp,
                        "tags": [{"name": "orig_tag", "namespace": "misc"}],
                        "pages": pages,
                        "total_pages": 22,
                        "next_url": None,
                    },
                    classify_gallery_group=lambda tags, fav: ("", ""),
                    emit_fn=lambda et, payload: events.append((et, payload)),
                )

            # 即使跨越两次 works_batch flush，也只翻译一次
            self.assertEqual(mock_tr.await_count, 1)
            self.assertEqual(mock_tr.await_args.args[0], orig_jp)

            work_batches = [p["items"][0] for et, p in events if et == "works_batch"]
            self.assertEqual(len(work_batches), 2)
            expected_dir = format_gallery_dir(orig_title, "12345")
            for w in work_batches:
                self.assertEqual(w["title"], "译后中文名")
                self.assertEqual(w["extra_metadata"]["gallery_folder"], expected_dir)
                self.assertIn({"name": "元のタイトル", "namespace": "misc"}, w["tags"])
            self.assertTrue(os.path.isdir(os.path.join(lib_dir, "0_Fav", expected_dir)))

    async def test_jmcomic_download_album_translates_once_and_preserves_dir(self) -> None:
        from plugins.jmcomic import album_downloader as jm_ad
        from plugins.jmcomic.fav_sync import format_album_dir
        from core.llm.title_translator import TranslatedTitleResult

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "jm_lib")
            os.makedirs(lib_dir, exist_ok=True)
            events: list[tuple[str, dict]] = []
            orig_title = "(C103) [Circle] 元の作品名 [中国翻訳]"

            class _FakeAlbum:
                name = orig_title
                description = "desc"
                authors = ["artist1"]
                works = []
                actors = []
                tags = ["tag1"]
                likes = 1
                views = 2
                comment_count = 0
                pub_date = "2025-01-01"
                update_date = "2025-01-02"
                episode_list = [(1001, 1, "Ch1"), (1002, 2, "Ch2")]

            class _FakePhoto:
                def __init__(self, pid):
                    self.photo_id = pid
                    self.scramble_id = "220980"
                    self.images = [{"url": f"https://cdn/{pid}/1.jpg", "filename_without_suffix": "00001"}]

            class _FakeAdapter:
                async def get_album_detail(self, aid):
                    return _FakeAlbum()

                async def pace_api(self):
                    return None

                async def get_photo_detail(self, pid, **kwargs):
                    return _FakePhoto(pid)

                async def download_image_bytes(self, url):
                    return b"img-bytes"

            class _FakeSaved:
                def __init__(self, path):
                    self.path = path
                    self.file_size = 9
                    self.media_type = "image"
                    self.width = 100
                    self.height = 100

            class _FakeDecoder:
                async def process_and_save_image(self, raw_bytes, output_dir, stem, **kwargs):
                    os.makedirs(output_dir, exist_ok=True)
                    fp = os.path.join(output_dir, f"{stem}.webp")
                    with open(fp, "wb") as f:
                        f.write(raw_bytes)
                    return _FakeSaved(fp)

            class _FakeJMSpider:
                cfg = {
                    "crawler": {"translate_title_to_zh": True, "image_format": "webp", "webp_quality": 90},
                    "network": {"retry_times": 1},
                    "llm": {"api_base": "http://127.0.0.1:11434/v1", "model": "local"},
                }
                db_path = os.path.join(tmp, "jmcomic.db")
                library_path = lib_dir
                active_target = ""
                current_page_num = 0
                stats = {"tweets": 0, "tags": 0, "downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0}

            mock_tr = AsyncMock(
                return_value=TranslatedTitleResult(
                    title="译后中文标题",
                    jp_tag="元の作品名",
                    translated=True,
                    from_cache=False,
                )
            )
            with patch("plugins.jmcomic.album_downloader.translate_and_extract_title", mock_tr):
                res = await jm_ad.download_single_album(
                    spider=_FakeJMSpider(),
                    adapter=_FakeAdapter(),
                    decoder=_FakeDecoder(),
                    album_id="998877",
                    fid="0",
                    fav_name="默认收藏夹",
                    fav_dir="默认收藏夹",
                    is_local=False,
                    local_state=None,
                    disk_index={},
                    mode="update",
                    stop_event=asyncio.Event(),
                    emit_fn=lambda et, payload: events.append((et, payload)),
                )

            # 两话共两次 flush，仅调用一次 LLM 翻译
            self.assertEqual(mock_tr.await_count, 1)
            expected_dir = format_album_dir(orig_title, "998877")
            self.assertEqual(res["album_dir_name"], expected_dir)
            self.assertTrue(os.path.isdir(os.path.join(lib_dir, "默认收藏夹", expected_dir)))

            work_batches = [p["items"][0] for et, p in events if et == "works_batch"]
            self.assertEqual(len(work_batches), 2)
            for w in work_batches:
                self.assertEqual(w["title"], "译后中文标题")
                self.assertEqual(w["folder_rel_path"], f"默认收藏夹/{expected_dir}")
                self.assertIn({"name": "元の作品名", "namespace": ""}, w["tags"])


if __name__ == "__main__":
    unittest.main()
