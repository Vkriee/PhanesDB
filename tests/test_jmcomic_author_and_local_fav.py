"""JMComic 目标作者检索去重、本地收藏子页自动删除与 config_updated 同步单测。"""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PIL import Image

from core.creeper import logger as jm_logger
from core.db.schema_sql import SCHEMA_SQL
from core.plugin_manager.event_processor import _PluginEventMixin
from core.plugin_manager.hook_loader import MoveFavoriteContext, OnlineActionError, UnfavoriteContext
from plugins.jmcomic.client_adapter import JmClientAdapter
from plugins.jmcomic.config import (
    LOCAL_FAV_DIR_NAME,
    LOCAL_FAV_HANDLE,
    atomic_remove_album_target,
    normalize_author_list,
    resolve_author_targets,
)
from plugins.jmcomic.core_hooks import (
    move_favorite_work,
    normalize_config,
    resolve_folder_role,
    resolve_targets,
    unfavorite_work,
)
from plugins.jmcomic.dedup import (
    DedupPolicy,
    analyze_album_version,
    author_matches_target,
    canonicalize_work_title,
    deduplicate_author_albums,
)
from plugins.jmcomic.image_decoder import JmImageDecoder
from plugins.jmcomic.spider import JMComicSpider


def _make_webp_bytes(color: tuple[int, int, int] = (80, 140, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="WEBP")
    return buf.getvalue()


class _FakeImgResp:
    def __init__(self, content: bytes, http_code: int = 200) -> None:
        self.content = content
        self.http_code = http_code


class _FakePhotoDetail:
    def __init__(self, photo_id: str, title: str, urls: list[str]) -> None:
        self.photo_id = photo_id
        self.id = photo_id
        self.name = title
        self.scramble_id = "220980"
        self.images = [
            {
                "download_url": u,
                "filename_without_suffix": f"{idx:05d}",
                "aid": photo_id,
                "scramble_id": self.scramble_id,
            }
            for idx, u in enumerate(urls, start=1)
        ]


class _FakeAlbumDetail:
    def __init__(self, aid: str, name: str, authors: list[str] | None = None) -> None:
        self.album_id = aid
        self.id = aid
        self.name = name
        self.title = name
        self.description = ""
        self.authors = list(authors or ["桃月すず"])
        self.works = []
        self.actors = []
        self.tags = []
        self.likes = 10
        self.views = 100
        self.comment_count = 1
        self.pub_date = "2025-05-01"
        self.update_date = "2025-05-01"
        self.episode_list = [(aid, 1, "第1话")]


class _FakeSearchPage:
    def __init__(
        self,
        content: list[tuple[str, dict]],
        *,
        page_count: int = 1,
        is_single_album: bool = False,
        single_album=None,
    ) -> None:
        self.content = content
        self.page_count = page_count
        self.is_single_album = is_single_album
        self.single_album = single_album


class _FakeFavPage:
    def __init__(self, content: list[tuple[str, dict]], folder_list: list[dict] | None = None) -> None:
        self.content = content
        self.folder_list = list(folder_list or [])
        self.total = len(content)
        self.page_count = 1


def _base_cfg(lib_path: str, **overrides) -> dict:
    cfg = {
        "paths": {"library_path": lib_path},
        "targets": {"authors": [], "albums": []},
        "auth": {"username": "", "password": "", "cookies": ""},
        "crawler": {
            "client_impl": "api",
            "crawl_favorites": False,
            "traverse_skip_favorites": False,
            "crawl_author_targets": True,
            "crawl_local_targets": True,
            "author_dedup_enabled": True,
            "author_prefer_uncensored": True,
            "author_preferred_language": "zh",
            "author_dedup_priority": "language_first",
            "author_exact_match": True,
            "disabled_collects_ids": [],
            "known_collects": [],
            "image_format": "webp",
            "webp_quality": 90,
            "gif_to_mp4": False,
            "api_delay_min": 0.0,
            "api_delay_max": 0.0,
            "image_concurrency": 2,
        },
        "network": {
            "api_domains": [],
            "html_domains": [],
            "proxy": None,
            "connect_timeout": 5,
            "read_timeout": 10,
            "retry_times": 1,
        },
    }
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    return cfg


class TestJMComicDedupEngine(unittest.TestCase):
    def test_canonicalize_groups_variants_and_preserves_parts(self) -> None:
        k1 = canonicalize_work_title("[C102] [社团A (桃月すず)] 放課後の秘密 [中国翻訳] [無修正] [DL版]", author="桃月すず")
        k2 = canonicalize_work_title("(C102) [桃月すず] 放課後の秘密 [个人汉化] [无修正]", author="桃月すず")
        k3 = canonicalize_work_title("[桃月すず] 放課後の秘密 [English] [Decensored]", author="桃月すず")
        k4 = canonicalize_work_title("[桃月すず] 放課後の秘密 无修正 中文版", author="桃月すず")
        self.assertEqual(k1, k2)
        self.assertEqual(k2, k3)
        self.assertEqual(k3, k4)

        # 不同卷号/上下篇/前后篇/不同原作副标题绝不可误合并
        v1 = canonicalize_work_title("[桃月すず] 放課後の秘密 1 [中国翻訳]", author="桃月すず")
        v2 = canonicalize_work_title("[桃月すず] 放課後の秘密 2 [中国翻訳]", author="桃月すず")
        self.assertNotEqual(v1, v2)

        p_up = canonicalize_work_title("[桃月すず] 夏日回忆 (上) [中国翻訳]", author="桃月すず")
        p_dn = canonicalize_work_title("[桃月すず] 夏日回忆 (下) [中国翻訳]", author="桃月すず")
        self.assertNotEqual(p_up, p_dn)

        pre = canonicalize_work_title("[桃月すず] 夏日回忆 [前篇] [汉化]", author="桃月すず")
        post = canonicalize_work_title("[桃月すず] 夏日回忆 [后篇] [汉化]", author="桃月すず")
        self.assertNotEqual(pre, post)

        par1 = canonicalize_work_title("[桃月すず] 温泉旅行 (原神) [中国翻訳]", author="桃月すず")
        par2 = canonicalize_work_title("[桃月すず] 温泉旅行 (蔚蓝档案) [中国翻訳]", author="桃月すず")
        self.assertNotEqual(par1, par2)

    def test_conflict_priority_language_first_vs_uncensored_first(self) -> None:
        items = [
            ("1001", {"name": "[桃月すず] 放課後の秘密 [無修正]", "author": "桃月すず"}),
            ("1002", {"name": "[桃月すず] 放課後の秘密 [中国翻訳]", "author": "桃月すず"}),
        ]

        # 默认：优先语言，再选无修正 -> 选中文有修 1002
        dec_lang = deduplicate_author_albums(
            items,
            target_author="桃月すず",
            policy=DedupPolicy(
                enabled=True,
                prefer_uncensored=True,
                preferred_language="zh",
                priority="language_first",
            ),
        )
        self.assertEqual([aid for aid, _ in dec_lang.selected], ["1002"])
        self.assertEqual(len(dec_lang.dropped), 1)
        self.assertEqual(dec_lang.dropped[0]["dropped_id"], "1001")

        # 切换：优先无修正，再选语言 -> 选无修日文 1001
        dec_unc = deduplicate_author_albums(
            items,
            target_author="桃月すず",
            policy=DedupPolicy(
                enabled=True,
                prefer_uncensored=True,
                preferred_language="zh",
                priority="uncensored_first",
            ),
        )
        self.assertEqual([aid for aid, _ in dec_unc.selected], ["1001"])

        # 若存在中文无修正 + AI 机翻无修正 -> 人工中文无修正胜出
        items_rich = items + [
            ("1003", {"name": "[桃月すず] 放課後の秘密 [中国翻訳] [無修正]", "author": "桃月すず"}),
            ("1004", {"name": "[桃月すず] 放課後の秘密 [AI機翻] [無修正]", "author": "桃月すず"}),
            ("1005", {"name": "[桃月すず] 放課後の秘密 [中国翻訳] [去码]", "author": "桃月すず"}),
        ]
        dec_best = deduplicate_author_albums(
            items_rich,
            target_author="桃月すず",
            policy=DedupPolicy(preferred_language="zh", prefer_uncensored=True, priority="language_first"),
        )
        self.assertEqual([aid for aid, _ in dec_best.selected], ["1003"])

        # 切换首选语言为日文 -> 选 1001
        dec_ja = deduplicate_author_albums(
            items_rich,
            target_author="桃月すず",
            policy=DedupPolicy(preferred_language="ja", prefer_uncensored=True, priority="language_first"),
        )
        self.assertEqual([aid for aid, _ in dec_ja.selected], ["1001"])

    def test_conflict_priority_keep_both(self) -> None:
        # 1. 存在语言与无修正冲突：保留最佳中文版(1002) + 最佳无修正版(1001)，多余译本与试看版仍被去重
        conflict_items = [
            ("1001", {"name": "[桃月すず] 放課後の秘密 [無修正] [DL版]", "author": "桃月すず"}),
            ("1006", {"name": "[桃月すず] 放課後の秘密 [無修正] [试看]", "author": "桃月すず"}),
            ("1002", {"name": "[桃月すず] 放課後の秘密 [中国翻訳]", "author": "桃月すず"}),
            ("1007", {"name": "[桃月すず] 放課後の秘密 [AI機翻]", "author": "桃月すず"}),
        ]
        dec_both = deduplicate_author_albums(
            conflict_items,
            target_author="桃月すず",
            policy=DedupPolicy(
                enabled=True,
                prefer_uncensored=True,
                preferred_language="zh",
                priority="keep_both",
            ),
        )
        self.assertEqual([aid for aid, _ in dec_both.selected], ["1002", "1001"])
        self.assertEqual({d["dropped_id"] for d in dec_both.dropped}, {"1006", "1007"})

        # 2. 已存在中文+原生无修正双优完美版(1003) -> 仅留 1 个，不重复下日文无修
        perfect_items = conflict_items + [
            ("1003", {"name": "[桃月すず] 放課後の秘密 [中国翻訳] [無修正]", "author": "桃月すず"}),
        ]
        dec_perfect = deduplicate_author_albums(
            perfect_items,
            target_author="桃月すず",
            policy=DedupPolicy(
                enabled=True,
                prefer_uncensored=True,
                preferred_language="zh",
                priority="keep_both",
            ),
        )
        self.assertEqual([aid for aid, _ in dec_perfect.selected], ["1003"])
        self.assertEqual(len(dec_perfect.dropped), 4)

        # 3. 另一语言并非无修正（仅未标注 vs 明确有修）-> 不误触发双留，仅保留中文版
        no_unc_items = [
            ("2001", {"name": "[桃月すず] 放課後の秘密 [中国翻訳] [有修正]", "author": "桃月すず"}),
            ("2002", {"name": "[桃月すず] 放課後の秘密 [生肉]", "author": "桃月すず"}),
        ]
        dec_no_unc = deduplicate_author_albums(
            no_unc_items,
            target_author="桃月すず",
            policy=DedupPolicy(
                enabled=True,
                prefer_uncensored=True,
                preferred_language="zh",
                priority="keep_both",
            ),
        )
        self.assertEqual([aid for aid, _ in dec_no_unc.selected], ["2001"])

        # 4. 关闭优先无修正或首选语言不限时退化为单选
        dec_off = deduplicate_author_albums(
            conflict_items,
            target_author="桃月すず",
            policy=DedupPolicy(
                enabled=True,
                prefer_uncensored=False,
                preferred_language="zh",
                priority="keep_both",
            ),
        )
        self.assertEqual([aid for aid, _ in dec_off.selected], ["1002"])

        # 5. normalize_config 放行 keep_both
        norm = normalize_config({"crawler": {"author_dedup_priority": "keep_both"}}, {})
        self.assertEqual(norm["crawler"]["author_dedup_priority"], "keep_both")

    def test_owned_album_tie_breaker_and_author_exact_match(self) -> None:
        self.assertTrue(author_matches_target({"author": "社团 (MANA)"}, "mana"))
        self.assertFalse(author_matches_target({"author": "MANAMI"}, "MANA"))
        # HTML 模式无 author 字段时保守放行
        self.assertTrue(author_matches_target({"name": "[MANA] 作品"}, "MANA"))

        items = [
            ("2001", {"name": "[MANA] 作品A [个人汉化] [無修正]", "author": "MANA"}),
            ("2002", {"name": "[MANA] 作品A [禁漫汉化] [無修正]", "author": "MANA"}),
            ("2003", {"name": "[MANAMI] 作品B [中国翻訳]", "author": "MANAMI"}),
        ]
        dec = deduplicate_author_albums(
            items,
            target_author="MANA",
            policy=DedupPolicy(enabled=True, exact_author_match=True),
            owned_album_ids={"2001"},
        )
        self.assertEqual(dec.filtered_by_author, 1)
        # 2001 与 2002 同等级，但 2001 已在本地库中，应优先保留 2001 不重复下载
        self.assertEqual([aid for aid, _ in dec.selected], ["2001"])

    def test_chinese_uncensored_retypeset_tags_category_and_author_kana(self) -> None:
        from plugins.jmcomic.dedup import analyze_album_version

        # 1. 复现截图场景：[eve重嵌][無修正] 必须击败仅有修的 [山櫻漢化]
        screenshot_items = [
            ("178684", {"name": "[山櫻漢化] [毛玉牛乳 (玉之けだま)] 全部君のせいだ。 II", "author": "玉之けだま"}),
            ("148212", {"name": "[靴下漢化組] (C97)[毛玉牛乳 (玉之けだま)] 全部君のせいだ。 II", "author": "玉之けだま"}),
            ("1225169", {"name": "[eve重嵌][無修正] (C97) [玉之けだま] 全部君のせいだ。II", "author": "玉之けだま"}),
            ("1453771", {"name": "[玉之けだま] 全部君のせいだ。II", "author": "玉之けだま"}),
        ]
        dec_title = deduplicate_author_albums(
            screenshot_items,
            target_author="玉之けだま",
            policy=DedupPolicy(
                enabled=True,
                prefer_uncensored=True,
                preferred_language="zh",
                priority="language_first",
            ),
        )
        self.assertEqual([aid for aid, _ in dec_title.selected], ["1225169"])

        # 2. 即使标题完全无汉化/重嵌字样，仅靠 tags=["中文"] 或 category_sub={"title": "漢化"} 也能准确识别中文无修
        tag_only_items = [
            ("178684", {"name": "[山櫻漢化] [玉之けだま] 全部君のせいだ。II", "author": "玉之けだま"}),
            (
                "1225169",
                {
                    "name": "[無修正] (C97) [玉之けだま] 全部君のせいだ。II",
                    "author": "玉之けだま",
                    "tags": ["中文", "全彩"],
                },
            ),
        ]
        dec_tags = deduplicate_author_albums(
            tag_only_items,
            target_author="玉之けだま",
            policy=DedupPolicy(enabled=True, prefer_uncensored=True, preferred_language="zh", priority="language_first"),
        )
        self.assertEqual([aid for aid, _ in dec_tags.selected], ["1225169"])

        cat_only_items = [
            ("178684", {"name": "[山櫻漢化] [玉之けだま] 全部君のせいだ。II", "author": "玉之けだま"}),
            (
                "1225169",
                {
                    "name": "[無修正] (C97) [玉之けだま] 全部君のせいだ。II",
                    "author": "玉之けだま",
                    "category": {"id": "1", "title": "同人"},
                    "category_sub": {"id": "2", "title": "漢化"},
                },
            ),
        ]
        dec_cat = deduplicate_author_albums(
            cat_only_items,
            target_author="玉之けだま",
            policy=DedupPolicy(enabled=True, prefer_uncensored=True, preferred_language="zh", priority="language_first"),
        )
        self.assertEqual([aid for aid, _ in dec_cat.selected], ["1225169"])

        # 3. 仅作者名含假名、正文纯中文时，不得误判为日文 ja
        info_kana_author = analyze_album_version("3001", "[玉之けだま] 全都是你的错", author="玉之けだま")
        self.assertEqual(info_kana_author.language, "unknown")

        # 4. 补全无圣光(2) > 去白光/去黑条(1) > 圣光/修正済(-1)
        self.assertEqual(analyze_album_version("3002", "作品 [无圣光]").uncensored_tier, 2)
        self.assertEqual(analyze_album_version("3003", "作品 [去白光]").uncensored_tier, 1)
        self.assertEqual(analyze_album_version("3004", "作品 [修正済]").uncensored_tier, -1)

    def test_html_bulk_tag_enrichment_and_fault_fallback(self) -> None:
        from types import SimpleNamespace
        from plugins.jmcomic.dedup import enrich_missing_tags_for_dedup

        html_pages_called: list[int] = []

        class _FakeHtmlEnrichAdapter:
            impl = "api"

            async def pace_api(self) -> None:
                return None

            async def search_author_html(self, author_query: str, *, page: int = 1):
                del author_query
                html_pages_called.append(page)
                if page == 1:
                    return SimpleNamespace(
                        content=[
                            ("5001", {"name": "[山櫻漢化] 全部君のせいだ。II", "tags": ["中文"]}),
                            ("5002", {"name": "[無修正] 全部君のせいだ。II", "tags": ["中文", "無修正"]}),
                        ],
                        page_count=2,
                        is_single_album=False,
                    )
                return SimpleNamespace(
                    content=[
                        ("5099", {"name": "独立单本作品", "tags": ["中文", "全彩"]}),
                    ],
                    page_count=2,
                    is_single_album=False,
                )

        raw_items = [
            ("5001", {"name": "[山櫻漢化] [玉之けだま] 全部君のせいだ。II", "author": "玉之けだま"}),
            ("5002", {"name": "[無修正] (C97) [玉之けだま] 全部君のせいだ。II", "author": "玉之けだま"}),
            ("5099", {"name": "[玉之けだま] 独立单本作品", "author": "玉之けだま"}),
        ]
        policy = DedupPolicy(enabled=True, prefer_uncensored=True, preferred_language="zh", priority="language_first")
        enriched, count = asyncio.run(
            enrich_missing_tags_for_dedup(
                raw_items,
                adapter=_FakeHtmlEnrichAdapter(),
                target_author="玉之けだま",
                policy=policy,
                max_pages=5,
            )
        )
        # 两页 HTML 搜索补齐全部 3 本标签，且 5002 凭借 tags=["中文","無修正"] 击败 5001
        self.assertEqual(html_pages_called, [1, 2])
        self.assertEqual(count, 3)
        dec = deduplicate_author_albums(enriched, target_author="玉之けだま", policy=policy)
        self.assertEqual([aid for aid, _ in dec.selected], ["5002", "5099"])

        # 故障注入：HTML 搜索报错时静默降级返回原列表，不中断去重流程
        class _FailingHtmlAdapter:
            impl = "api"

            async def search_author_html(self, author_query: str, *, page: int = 1):
                raise RuntimeError("html mirror blocked")

        fallback_items, fallback_count = asyncio.run(
            enrich_missing_tags_for_dedup(
                raw_items,
                adapter=_FailingHtmlAdapter(),
                target_author="玉之けだま",
                policy=policy,
            )
        )
        self.assertEqual(fallback_count, 0)
        self.assertEqual(len(fallback_items), len(raw_items))

        info_tag = analyze_album_version("3001", "[MANA] 作品C", tags=["無修正", "漢化"], author="MANA")
        self.assertEqual(info_tag.language, "zh")
        self.assertEqual(info_tag.uncensored_tier, 2)


class TestJMComicHooksAndConfig(unittest.IsolatedAsyncioTestCase):
    async def test_resolve_targets_by_list_key_and_author_folder_role(self) -> None:
        # targets.authors 保留英文作者内部空格，逗号/换行分隔并去重
        res_authors = await resolve_targets("John Doe, 桃月すず\njohn doe；Asanagi", {}, list_key="targets.authors")
        self.assertEqual(res_authors["targets"], ["John Doe", "桃月すず", "Asanagi"])
        self.assertEqual(res_authors["failed"], [])

        # targets.albums 及默认空 list_key 均解析车牌号
        res_albums = await resolve_targets("JM422866 https://18comic.vip/album/123456/", {}, list_key="targets.albums")
        self.assertEqual(res_albums["targets"], ["422866", "123456"])
        res_default = await resolve_targets("422866", {})
        self.assertEqual(res_default["targets"], ["422866"])

        # normalize_config 清洗 authors 与非法枚举值回退默认值
        cleaned = normalize_config(
            {
                "targets": {"authors": ["桃月すず", "桃月すず", "MANA"], "albums": ["JM100"]},
                "crawler": {"author_preferred_language": "invalid", "author_dedup_priority": "bad"},
            },
            {},
        )
        self.assertEqual(cleaned["targets"]["authors"], ["桃月すず", "MANA"])
        self.assertEqual(cleaned["targets"]["albums"], ["100"])
        self.assertEqual(cleaned["crawler"]["author_preferred_language"], "zh")
        self.assertEqual(cleaned["crawler"]["author_dedup_priority"], "language_first")
        self.assertEqual(normalize_author_list("A, B\na"), ["A", "B"])
        self.assertEqual(resolve_author_targets("# comment\nA")["targets"], ["A"])

        # 作者目录不可在线取消收藏 / 不可移动在线收藏夹
        self.assertEqual(
            resolve_folder_role({"handle": "桃月すず", "folder_rel_path": "桃月すず", "group_type": "author"}, {}),
            {"is_likes_folder": False, "can_move_favorite": False},
        )
        dummy_dir = Path(tempfile.gettempdir())
        with self.assertRaises(OnlineActionError):
            await unfavorite_work(
                {"work_id": "422866", "creator_handle": "桃月すず", "creator_group_type": "author"},
                {},
                UnfavoriteContext(plugin_id="jmcomic", source="jmcomic", plugin_dir=dummy_dir),
            )
        with self.assertRaises(OnlineActionError):
            await move_favorite_work(
                {"work_id": "422866", "creator_handle": "桃月すず", "creator_group_type": "author"},
                {"folder_id": "12", "name": "精选"},
                {},
                MoveFavoriteContext(plugin_id="jmcomic", source="jmcomic", plugin_dir=dummy_dir),
            )

    def test_atomic_remove_album_target_preserves_concurrent_user_additions(self) -> None:
        """故障注入：爬虫运行期间用户新增了车牌号 99999，原子移除 422866 时不得覆盖 99999。"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"targets": {"authors": ["桃月すず"], "albums": ["422866", "555555", "99999"]}}, f)

            removed = atomic_remove_album_target(tmp, "JM422866")
            self.assertTrue(removed)
            with open(cfg_path, "r", encoding="utf-8") as f:
                after = json.load(f)
            self.assertEqual(after["targets"]["albums"], ["555555", "99999"])
            self.assertEqual(after["targets"]["authors"], ["桃月すず"])

            # 重复移除不存在项返回 False
            self.assertFalse(atomic_remove_album_target(tmp, "422866"))


class TestJMComicSpiderAuthorAndLocalConsume(unittest.IsolatedAsyncioTestCase):
    async def test_author_crawl_dedup_no_copy_and_local_fav_auto_remove(self) -> None:
        """端到端：收藏夹优先不建副本 + 作者检索自动去重落盘作者目录 + 本地收藏完成后原子删除并发 config_updated + 失败保留。"""
        img_bytes = _make_webp_bytes()

        class _MockClient:
            def __init__(self) -> None:
                self.search_calls: list[tuple[str, int]] = []
                self.album_calls: list[str] = []

            def login(self, username: str, password: str):
                return SimpleNamespace(res_data={"uid": "1", "username": username})

            def favorite_folder(self, page: int = 1, folder_id: str = "0", username: str = ""):
                # 账号收藏夹已包含 1002（同作品同时在作者搜索结果中，验证不建副本）
                return _FakeFavPage([("1002", {"name": "[桃月すず] 收藏作品 [中国翻訳]"})], folder_list=[])

            def search_author(self, query: str, page: int = 1, order_by: str = "mr"):
                self.search_calls.append((query, page))
                if page == 1:
                    return _FakeSearchPage(
                        [
                            ("1002", {"name": "[桃月すず] 收藏作品 [中国翻訳]", "author": "桃月すず"}),
                            ("2001", {"name": "[桃月すず] 新刊A [無修正]", "author": "桃月すず"}),
                            ("2002", {"name": "[桃月すず] 新刊A [中国翻訳] [無修正]", "author": "桃月すず"}),
                            ("2003", {"name": "[其他作者] 干扰作品 [中国翻訳]", "author": "其他作者"}),
                        ],
                        page_count=2,
                    )
                # 故障注入：第 2 页返回与第 1 页重复条目，验证分页熔断不会死循环
                return _FakeSearchPage(
                    [("2002", {"name": "[桃月すず] 新刊A [中国翻訳] [無修正]", "author": "桃月すず"})],
                    page_count=5,
                )

            def get_album_detail(self, aid: str):
                self.album_calls.append(aid)
                if aid == "40404":
                    raise RuntimeError("album not found 404")
                titles = {
                    "1002": "[桃月すず] 收藏作品 [中国翻訳]",
                    "2002": "[桃月すず] 新刊A [中国翻訳] [無修正]",
                    "3001": "本地收藏成功本",
                }
                return _FakeAlbumDetail(aid, titles.get(aid, f"JM{aid}"))

            def get_photo_detail(self, pid: str, fetch_album: bool = False, fetch_scramble_id: bool = True):
                return _FakePhotoDetail(pid, "第1话", [f"https://cdn.test/{pid}/001.webp"])

            def get_jm_image(self, url: str):
                return _FakeImgResp(img_bytes, 200)

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "lib")
            cfg = _base_cfg(
                lib_dir,
                auth={"username": "u", "password": "p"},
                targets={"authors": ["桃月すず"], "albums": ["3001", "40404", "1002"]},
                crawler={"crawl_favorites": True, "crawl_author_targets": True, "crawl_local_targets": True},
            )
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)

            events: list[tuple[str, dict]] = []
            client = _MockClient()
            spider = JMComicSpider(
                cfg=cfg,
                db_path=os.path.join(tmp, "jm.db"),
                plugin_dir=tmp,
                adapter=JmClientAdapter(cfg, client=client, max_app_retries=0),
                decoder=JmImageDecoder(max_workers=1, ffmpeg_bin=None),
                emit_fn=lambda ev, data: events.append((ev, data)),
            )
            await spider.run()

            # 1) 搜索分页遇到重复页立即熔断（仅请求第 1、2 页）
            self.assertEqual(client.search_calls, [("桃月すず", 1), ("桃月すず", 2)])

            # 2) 去重后只下载了 2002（未下载 2001 和干扰项 2003），且 1002 仅联网下载一次，作者侧通过零流量硬链接共存
            self.assertNotIn("2001", client.album_calls)
            self.assertNotIn("2003", client.album_calls)
            self.assertEqual(client.album_calls.count("1002"), 1)
            self.assertEqual(client.album_calls.count("2002"), 1)

            # 3) 作者目录下存在 2002，且 1002 与默认收藏夹双目录硬链接共存（同一物理 inode）
            author_dir = os.path.join(lib_dir, "桃月すず")
            self.assertTrue(os.path.isdir(author_dir))
            author_sub = os.listdir(author_dir)
            self.assertTrue(any("(2002)" in name for name in author_sub))
            author_1002_dir = next((name for name in author_sub if "(1002)" in name), None)
            self.assertIsNotNone(author_1002_dir)
            fav_dir = os.path.join(lib_dir, "默认收藏夹")
            fav_1002_dir = next((name for name in os.listdir(fav_dir) if "(1002)" in name), None)
            self.assertIsNotNone(fav_1002_dir)
            self.assertTrue(
                os.path.samefile(
                    os.path.join(fav_dir, fav_1002_dir, "001.webp"),
                    os.path.join(author_dir, author_1002_dir, "001.webp"),
                )
            )

            # 4) creator_profile 正确发射作者身份 (handle="桃月すず", group_type="author")
            author_profiles = [
                d for ev, d in events if ev == "creator_profile" and d.get("handle") == "桃月すず"
            ]
            self.assertEqual(len(author_profiles), 1)
            self.assertEqual(author_profiles[0]["group_type"], "author")

            # 5) 本地收藏：3001 爬取成功移除、1002 已被收藏夹覆盖移除、40404 失败保留在待爬取项
            with open(cfg_path, "r", encoding="utf-8") as f:
                saved_cfg = json.load(f)
            self.assertEqual(saved_cfg["targets"]["albums"], ["40404"])

            cfg_events = [d for ev, d in events if ev == "config_updated"]
            self.assertEqual({d["album_id"] for d in cfg_events}, {"3001", "1002"})

    async def test_single_creator_author_and_single_album_redirect(self) -> None:
        """--single-creator <作者名> 仅跑该作者，并正确处理搜索接口单本重定向 is_single_album。"""
        img_bytes = _make_webp_bytes()

        class _RedirectClient:
            def search_author(self, query: str, page: int = 1, order_by: str = "mr"):
                album = _FakeAlbumDetail("77777", f"[{query}] 唯一作品 [中国翻訳]", authors=[query])
                return _FakeSearchPage([], page_count=1, is_single_album=True, single_album=album)

            def get_album_detail(self, aid: str):
                return _FakeAlbumDetail(aid, "[Asanagi] 唯一作品 [中国翻訳]", authors=["Asanagi"])

            def get_photo_detail(self, pid: str, fetch_album: bool = False, fetch_scramble_id: bool = True):
                return _FakePhotoDetail(pid, "第1话", [f"https://cdn.test/{pid}/001.webp"])

            def get_jm_image(self, url: str):
                return _FakeImgResp(img_bytes, 200)

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "lib")
            cfg = _base_cfg(lib_dir, targets={"authors": ["Asanagi"], "albums": ["99999"]})
            spider = JMComicSpider(
                cfg=cfg,
                db_path=os.path.join(tmp, "jm.db"),
                plugin_dir=tmp,
                single_creator="Asanagi",
                adapter=JmClientAdapter(cfg, client=_RedirectClient(), max_app_retries=0),
                decoder=JmImageDecoder(max_workers=1, ffmpeg_bin=None),
            )
            await spider.run()
            self.assertTrue(os.path.isdir(os.path.join(lib_dir, "Asanagi")))
            self.assertFalse(os.path.isdir(os.path.join(lib_dir, LOCAL_FAV_DIR_NAME)))

    async def test_event_processor_handles_config_updated_event(self) -> None:
        """父进程 EventProcessor 收到 config_updated 事件后重读插件配置并广播 WS plugin_updated。"""

        class _DummyHost(_PluginEventMixin):
            def __init__(self) -> None:
                self.logs: list[tuple[str, str]] = []
                self.ws_emits: list[tuple[str, str, dict, str]] = []
                self._custom_event_handlers: dict = {}

            def _append_log(self, plugin, level: str, message: str, *, instance=None) -> None:
                self.logs.append((level, message))

            def _emit_ws(self, event_type: str, plugin_id: str, data: dict, *, instance_id: str = "default") -> None:
                self.ws_emits.append((event_type, plugin_id, data, instance_id))

        host = _DummyHost()
        plugin = MagicMock()
        plugin.id = "jmcomic"
        plugin.source = "jmcomic"
        plugin.serialize.return_value = {"id": "jmcomic", "config": {"targets": {"albums": []}}}
        inst = SimpleNamespace(instance_id="default", status={}, lock=None)

        await host._handle_plugin_event(
            plugin,
            inst,
            {"type": "config_updated", "data": {"album_id": "3001", "message": "JM3001 爬取完成，已移除"}},
        )

        plugin.serialize.assert_called_once_with(probe_env=False)
        self.assertEqual(host.logs, [("SAVE", "JM3001 爬取完成，已移除")])
        self.assertEqual(len(host.ws_emits), 1)
        self.assertEqual(host.ws_emits[0][0], "plugin_updated")
        self.assertEqual(host.ws_emits[0][1], "jmcomic")

    async def test_author_crawl_llm_dedup_merges_cross_language_local_ref_and_cache(self) -> None:
        """端到端：LLM 开启时加载本地未上榜参考、合并跨语言/本地覆盖/自定义排除，且二次运行命中缓存 0 调用。"""
        img_bytes = _make_webp_bytes()

        class _LlmCrossLangClient:
            def __init__(self) -> None:
                self.album_calls: list[str] = []

            def search_author(self, query: str, page: int = 1, order_by: str = "mr"):
                return _FakeSearchPage(
                    [
                        ("5001", {"name": "[桃月すず] 放課後の秘密 [生肉]", "author": "桃月すず"}),
                        ("5002", {"name": "[桃月すず] 放学后的秘密 [中国翻訳] [無修正]", "author": "桃月すず"}),
                        ("5003", {"name": "[桃月すず] Old Story [Raw]", "author": "桃月すず"}),
                        ("5004", {"name": "[桃月すず] 新作试看版 [中国翻訳]", "author": "桃月すず"}),
                    ],
                    page_count=1,
                )

            def get_album_detail(self, aid: str):
                self.album_calls.append(aid)
                titles = {
                    "5002": "[桃月すず] 放学后的秘密 [中国翻訳] [無修正]",
                }
                return _FakeAlbumDetail(aid, titles.get(aid, f"JM{aid}"), authors=["桃月すず"])

            def get_photo_detail(self, pid: str, fetch_album: bool = False, fetch_scramble_id: bool = True):
                return _FakePhotoDetail(pid, "第1话", [f"https://cdn.test/{pid}/001.webp"])

            def get_jm_image(self, url: str):
                return _FakeImgResp(img_bytes, 200)

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "lib")
            db_path = os.path.join(tmp, "jm.db")

            # 预置本地数据库中的未上榜旧本子 4001，供 load_author_local_references 作为 local_only 参考传入 LLM
            conn = sqlite3.connect(db_path)
            try:
                conn.executescript(SCHEMA_SQL)
                conn.execute(
                    "INSERT INTO creators (source, handle, display_name, folder_rel_path) VALUES (?, ?, ?, ?)",
                    ("jmcomic", "桃月すず", "桃月すず", "桃月すず"),
                )
                creator_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                conn.execute(
                    """
                    INSERT INTO works (
                        source, work_id, creator_id, title, author_handle, author_name, tags_json, trashed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        "jmcomic",
                        "4001",
                        creator_id,
                        "[桃月すず] 往日故事 [中国翻訳] [無修正]",
                        "桃月すず",
                        "桃月すず",
                        json.dumps(["無修正", "漢化"], ensure_ascii=False),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            cfg = _base_cfg(
                lib_dir,
                targets={"authors": ["桃月すず"], "albums": []},
                crawler={
                    "crawl_favorites": False,
                    "crawl_author_targets": True,
                    "crawl_local_targets": False,
                    "author_dedup_enabled": True,
                    "author_dedup_llm_enabled": True,
                    "author_dedup_llm_custom_prompt": "不要试看版",
                },
                llm={
                    "api_base": "https://llm.example/v1",
                    "api_key": "sk-test-llm-key",
                    "model": "test-model",
                    "timeout_sec": 30,
                },
            )

            llm_prompts: list[str] = []

            async def _fake_llm(messages: list[dict[str, str]]) -> str:
                user_msg = "\n".join(m.get("content", "") for m in messages if m.get("role") == "user")
                llm_prompts.append(user_msg)
                return json.dumps(
                    {
                        "drops": [
                            {
                                "dropped_id": "5001",
                                "kept_id": "5002",
                                "drop_type": "duplicate",
                                "reason": "与 #5002 为同一作品的跨语言版本，保留中文无修正版",
                            },
                            {
                                "dropped_id": "5003",
                                "kept_id": "4001",
                                "drop_type": "duplicate",
                                "reason": "本地库已有中文无修正版 #4001",
                            },
                            {
                                "dropped_id": "5004",
                                "kept_id": None,
                                "drop_type": "custom_exclusion",
                                "reason": "命中用户补充偏好：排除试看版",
                            },
                        ]
                    },
                    ensure_ascii=False,
                )

            info_logs: list[str] = []
            client1 = _LlmCrossLangClient()
            with patch.object(
                jm_logger,
                "info",
                side_effect=lambda mod, cat, msg: info_logs.append(f"{mod}/{cat}:{msg}"),
            ):
                spider1 = JMComicSpider(
                    cfg=cfg,
                    db_path=db_path,
                    plugin_dir=tmp,
                    adapter=JmClientAdapter(cfg, client=client1, max_app_retries=0),
                    decoder=JmImageDecoder(max_workers=1, ffmpeg_bin=None),
                    llm_client=_fake_llm,
                )
                await spider1.run()

            # 1) 本地库未上榜参考 4001 已传入 LLM，且仅下载保留项 5002
            self.assertEqual(len(llm_prompts), 1)
            self.assertIn('"4001"', llm_prompts[0])
            self.assertEqual(client1.album_calls, ["5002"])
            self.assertTrue(any("LLM 去重 3 部（含自定义排除 1 部，实时推理）" in s for s in info_logs))
            self.assertTrue(any("[LLM去重] 跳过 #5003" in s and "（本地库已有）" in s for s in info_logs))
            self.assertTrue(any("[LLM自定义排除] 跳过 #5004" in s for s in info_logs))

            # 2) 二次运行同一作者：命中本地原子缓存，LLM 调用次数不增加
            info_logs_second: list[str] = []
            client2 = _LlmCrossLangClient()
            with patch.object(
                jm_logger,
                "info",
                side_effect=lambda mod, cat, msg: info_logs_second.append(f"{mod}/{cat}:{msg}"),
            ):
                spider2 = JMComicSpider(
                    cfg=cfg,
                    db_path=db_path,
                    plugin_dir=tmp,
                    adapter=JmClientAdapter(cfg, client=client2, max_app_retries=0),
                    decoder=JmImageDecoder(max_workers=1, ffmpeg_bin=None),
                    llm_client=_fake_llm,
                )
                await spider2.run()

            self.assertEqual(len(llm_prompts), 1)
            self.assertEqual(client2.album_calls, ["5002"])
            self.assertTrue(any("命中缓存" in s for s in info_logs_second))

    async def test_author_crawl_llm_failure_strict_protection_skips_only_failed_author(self) -> None:
        """故障注入：LLM 异常时按严格保护跳过失败作者（0 下载且日志脱敏），但后续作者与本地收藏正常完成。"""
        img_bytes = _make_webp_bytes()
        secret_key = "sk-super-secret-phase3-999"

        class _MultiAuthorClient:
            def __init__(self) -> None:
                self.album_calls: list[str] = []

            def search_author(self, query: str, page: int = 1, order_by: str = "mr"):
                if query == "故障作者":
                    return _FakeSearchPage(
                        [
                            ("6001", {"name": "[故障作者] 作品Alpha [生肉]", "author": "故障作者"}),
                            ("6002", {"name": "[故障作者] 作品阿尔法 [中国翻訳]", "author": "故障作者"}),
                        ],
                        page_count=1,
                    )
                return _FakeSearchPage(
                    [
                        ("7001", {"name": "[正常作者] 作品Beta [生肉]", "author": "正常作者"}),
                        ("7002", {"name": "[正常作者] 作品贝塔 [中国翻訳]", "author": "正常作者"}),
                    ],
                    page_count=1,
                )

            def get_album_detail(self, aid: str):
                self.album_calls.append(aid)
                titles = {
                    "7002": "[正常作者] 作品贝塔 [中国翻訳]",
                    "88888": "本地收藏不受影响本",
                }
                author = "正常作者" if aid == "7002" else "其他作者"
                return _FakeAlbumDetail(aid, titles.get(aid, f"JM{aid}"), authors=[author])

            def get_photo_detail(self, pid: str, fetch_album: bool = False, fetch_scramble_id: bool = True):
                return _FakePhotoDetail(pid, "第1话", [f"https://cdn.test/{pid}/001.webp"])

            def get_jm_image(self, url: str):
                return _FakeImgResp(img_bytes, 200)

        async def _flaky_llm(messages: list[dict[str, str]]) -> str:
            joined = "\n".join(m.get("content", "") for m in messages)
            if "故障作者" in joined:
                raise TimeoutError(f"upstream timeout while sending Bearer {secret_key}")
            return json.dumps(
                {
                    "drops": [
                        {
                            "dropped_id": "7001",
                            "kept_id": "7002",
                            "drop_type": "duplicate",
                            "reason": "保留中文译本 #7002",
                        }
                    ]
                },
                ensure_ascii=False,
            )

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "lib")
            cfg = _base_cfg(
                lib_dir,
                targets={"authors": ["故障作者", "正常作者"], "albums": ["88888"]},
                crawler={
                    "crawl_favorites": False,
                    "crawl_author_targets": True,
                    "crawl_local_targets": True,
                    "author_dedup_enabled": True,
                    "author_dedup_llm_enabled": True,
                },
                llm={
                    "api_base": "https://llm.example/v1",
                    "api_key": secret_key,
                    "model": "test-model",
                    "timeout_sec": 30,
                },
            )
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)

            error_logs: list[str] = []
            client = _MultiAuthorClient()
            with patch.object(
                jm_logger,
                "error",
                side_effect=lambda mod, cat, msg: error_logs.append(f"{mod}/{cat}:{msg}"),
            ):
                spider = JMComicSpider(
                    cfg=cfg,
                    db_path=os.path.join(tmp, "jm.db"),
                    plugin_dir=tmp,
                    adapter=JmClientAdapter(cfg, client=client, max_app_retries=0),
                    decoder=JmImageDecoder(max_workers=1, ffmpeg_bin=None),
                    llm_client=_flaky_llm,
                )
                await spider.run()

            # 1) 故障作者严格保护：0 下载且未建目录
            self.assertNotIn("6001", client.album_calls)
            self.assertNotIn("6002", client.album_calls)
            self.assertFalse(os.path.isdir(os.path.join(lib_dir, "故障作者")))

            # 2) 错误日志明确提示严格保护跳过，且绝对无明文密钥泄露
            self.assertTrue(any("按严格保护策略跳过本轮下载" in s and "故障作者" in s for s in error_logs))
            self.assertFalse(any(secret_key in s for s in error_logs))

            # 3) 正常作者与阶段三本地收藏均不受影响
            self.assertEqual(client.album_calls, ["7002", "88888"])
            self.assertTrue(os.path.isdir(os.path.join(lib_dir, "正常作者")))
            with open(cfg_path, "r", encoding="utf-8") as f:
                saved_cfg = json.load(f)
            self.assertEqual(saved_cfg["targets"]["albums"], [])

    async def test_author_crawl_llm_disabled_preserves_pure_rule_behavior(self) -> None:
        """LLM 关闭时零调用 LLM，100% 维持纯规则去重与下载行为。"""
        img_bytes = _make_webp_bytes()

        class _RuleOnlyClient:
            def __init__(self) -> None:
                self.album_calls: list[str] = []

            def search_author(self, query: str, page: int = 1, order_by: str = "mr"):
                return _FakeSearchPage(
                    [
                        ("9001", {"name": "[桃月すず] 同名本 [無修正]", "author": "桃月すず"}),
                        ("9002", {"name": "[桃月すず] 同名本 [中国翻訳] [無修正]", "author": "桃月すず"}),
                        ("9003", {"name": "[桃月すず] 另一本 [中国翻訳]", "author": "桃月すず"}),
                    ],
                    page_count=1,
                )

            def get_album_detail(self, aid: str):
                self.album_calls.append(aid)
                return _FakeAlbumDetail(aid, f"[桃月すず] 本子{aid}", authors=["桃月すず"])

            def get_photo_detail(self, pid: str, fetch_album: bool = False, fetch_scramble_id: bool = True):
                return _FakePhotoDetail(pid, "第1话", [f"https://cdn.test/{pid}/001.webp"])

            def get_jm_image(self, url: str):
                return _FakeImgResp(img_bytes, 200)

        def _forbidden_llm(_messages):
            raise AssertionError("author_dedup_llm_enabled=False 时绝不应调用 LLM")

        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = os.path.join(tmp, "lib")
            cfg = _base_cfg(
                lib_dir,
                targets={"authors": ["桃月すず"], "albums": []},
                crawler={
                    "crawl_favorites": False,
                    "crawl_author_targets": True,
                    "crawl_local_targets": False,
                    "author_dedup_enabled": True,
                    "author_dedup_llm_enabled": False,
                },
            )
            info_logs: list[str] = []
            client = _RuleOnlyClient()
            with patch.object(
                jm_logger,
                "info",
                side_effect=lambda mod, cat, msg: info_logs.append(f"{mod}/{cat}:{msg}"),
            ):
                spider = JMComicSpider(
                    cfg=cfg,
                    db_path=os.path.join(tmp, "jm.db"),
                    plugin_dir=tmp,
                    adapter=JmClientAdapter(cfg, client=client, max_app_retries=0),
                    decoder=JmImageDecoder(max_workers=1, ffmpeg_bin=None),
                    llm_client=_forbidden_llm,
                )
                await spider.run()

            self.assertEqual(client.album_calls, ["9002", "9003"])
            self.assertTrue(any("[规则去重] 跳过 #9001" in s for s in info_logs))
            self.assertFalse(any("LLM 去重" in s for s in info_logs))


if __name__ == "__main__":
    unittest.main()
