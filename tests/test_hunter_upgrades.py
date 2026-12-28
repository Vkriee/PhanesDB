"""
针对以下 5 项升级的离线自动化单元测试：
1. ONNX 模型管理状态探测与卸载清理
2. 哈基米新建对话随机动漫角色名（不重复、耗尽回退后缀）
3. GUI 全局配置一键重置（保留 storage 路径）
4. AI 固定 JSON 覆盖策略解析与 pinned_tags 保护
5. 三阶段选图质量过滤（分辨率/比例/站点热度/低质黑名单豁免/技术画质分）
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest

from PIL import Image, ImageDraw

from core.app_config import DEFAULT_APP_SETTINGS, load_app_settings, reset_app_settings, update_app_settings
from plugins.hunter.chat_service import apply_policy_override, extract_json_object
from plugins.hunter.quality_filter import evaluate_candidate_precheck
from plugins.hunter.session_store import HunterSessionStore
from plugins.hunter.wanderer import BooruCandidate


def _make_rich_image_bytes(size: tuple[int, int] = (256, 256)) -> bytes:
    im = Image.new("RGB", size, (30, 50, 90))
    draw = ImageDraw.Draw(im)
    for i in range(0, size[0], 16):
        draw.rectangle([i, 0, i + 8, size[1]], fill=((i * 3) % 255, (i * 5 + 60) % 255, 180))
    draw.ellipse([40, 40, 210, 210], fill=(240, 90, 120), outline=(255, 255, 255), width=4)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _make_blank_white_bytes(size: tuple[int, int] = (256, 256)) -> bytes:
    im = Image.new("RGB", size, (254, 254, 254))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class TestHunterUpgrades(unittest.TestCase):
    def test_anime_names_random_unique(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HunterSessionStore(os.path.join(tmp, "hunter_sessions.db"))
            try:
                titles = [store.create_session()["title"] for _ in range(25)]
                self.assertEqual(len(titles), len(set(titles)))
                for t in titles:
                    self.assertNotEqual(t, "新捕猎对话")
                    self.assertTrue(len(t) >= 1)
            finally:
                store.close_all()

    def test_ai_fixed_json_override_and_pinned_protection(self) -> None:
        raw = (
            '```json\n'
            '{"reply": "已更新：#white_hair #red_eyes", '
            '"positive_tags": ["white_hair", "red_eyes"], '
            '"negative_tags": ["mecha"], '
            '"run_constraints": {"target_keep_count": 20}}\n'
            '```'
        )
        parsed = extract_json_object(raw)
        self.assertIsNotNone(parsed)
        cur = {
            "positive_tags": ["old_tag", "locked_tag"],
            "negative_tags": ["old_bad"],
            "pinned_tags": ["locked_tag"],
            "run_constraints": {"target_keep_count": 10},
        }
        nxt, diff = apply_policy_override(cur, parsed or {})
        # old_tag 应被新 JSON 覆盖移除，但 locked_tag 必须被 pinned_tags 保护保留
        self.assertNotIn("old_tag", nxt["positive_tags"])
        self.assertIn("white_hair", nxt["positive_tags"])
        self.assertIn("red_eyes", nxt["positive_tags"])
        self.assertIn("locked_tag", nxt["positive_tags"])
        self.assertEqual(nxt["negative_tags"], ["mecha"])
        # 待审池上限恒定锁定为 30，对话 JSON 不可篡改
        self.assertEqual(nxt["run_constraints"]["target_keep_count"], 30)
        self.assertNotIn("max_duration_sec", nxt["run_constraints"])
        self.assertIn("add_positive_tags", diff)

    def test_precheck_site_score_and_danbooru_tier_degradation(self) -> None:
        import asyncio
        from plugins.hunter.sources import list_sources
        from plugins.hunter.sources.danbooru import DANBOORU_SCORE_TIERS, DanbooruSource
        from plugins.hunter.tag_resolver import default_tag_resolver
        from plugins.hunter.wanderer import BooruWanderer

        # 仅保留 pixiv 与 danbooru，不再注册 safebooru / yandere
        self.assertEqual(set(list_sources()), {"pixiv", "danbooru"})

        good = BooruCandidate(
            source_site="danbooru",
            source_work_id="101",
            source_url="https://danbooru.donmai.us/posts/101",
            title="danbooru_101",
            artist_name="artist",
            preview_url="https://example.com/p.jpg",
            original_url="https://example.com/o.jpg",
            tags=["silver_hair", "1girl", "highres"],
            score=42,
            width=1600,
            height=2200,
            published_at=0,
        )
        ok, reason = evaluate_candidate_precheck(
            good,
            positive_tags=["silver_hair"],
            negative_tags=[],
            global_exclude_tags=["sketch", "lowres"],
        )
        self.assertTrue(ok, reason)

        # 低分辨率被拦截
        low_res = BooruCandidate(**{**good.__dict__, "width": 480, "height": 640})
        ok_lr, reason_lr = evaluate_candidate_precheck(
            low_res, positive_tags=["silver_hair"], negative_tags=[], global_exclude_tags=[]
        )
        self.assertFalse(ok_lr)
        self.assertTrue(reason_lr.startswith("low_res"))

        # Danbooru 不再走本地默认分数门槛（已在搜索式通过 score:>= 过滤）
        low_dan = BooruCandidate(**{**good.__dict__, "score": 3})
        ok_dan, _ = evaluate_candidate_precheck(
            low_dan, positive_tags=["silver_hair"], negative_tags=[], global_exclude_tags=[]
        )
        self.assertTrue(ok_dan)

        # Pixiv 点赞低于 100 被拦截，>= 100 放行
        px_low = BooruCandidate(**{**good.__dict__, "source_site": "pixiv", "score": 99})
        ok_px_low, reason_px_low = evaluate_candidate_precheck(
            px_low, positive_tags=["silver_hair"], negative_tags=[], global_exclude_tags=[]
        )
        self.assertFalse(ok_px_low)
        self.assertTrue(reason_px_low.startswith("low_score"))

        px_ok = BooruCandidate(**{**good.__dict__, "source_site": "pixiv", "score": 100})
        ok_px, _ = evaluate_candidate_precheck(
            px_ok, positive_tags=["silver_hair"], negative_tags=[], global_exclude_tags=[]
        )
        self.assertTrue(ok_px)

        # 用户显式要求 sketch 时自动豁免全局排除
        sketch_cand = BooruCandidate(**{**good.__dict__, "tags": ["silver_hair", "sketch"]})
        ok_ex, _ = evaluate_candidate_precheck(
            sketch_cand, positive_tags=["silver_hair", "sketch"], negative_tags=[], global_exclude_tags=["sketch"]
        )
        self.assertTrue(ok_ex)

        # Danbooru 分级降级：256 -> 128 -> 64 -> 32 -> 16 -> 全部搜完停止
        self.assertEqual(DANBOORU_SCORE_TIERS, (256, 128, 64, 32, 16))
        wanderer = BooruWanderer({}, auth_cfg={"tag_query_limit": 3})
        wanderer._danbooru_alias_cache.update({"white_hair": "white_hair", "red_eyes": "red_eyes"})
        called_posts_queries: list[str] = []

        class _FakeResp:
            def __init__(self, payload: object):
                self._payload = payload

            def json(self) -> object:
                return self._payload

        async def _fake_get(client, url, *, params=None, **kwargs):
            tags_q = str((params or {}).get("tags") or "")
            if "counts/posts.json" in url:
                # 256 有 2 页，128 有 0 页，64/32/16 各有 1 页
                if "score:>=256" in tags_q:
                    return _FakeResp({"counts": {"posts": 48}})
                if "score:>=128" in tags_q:
                    return _FakeResp({"counts": {"posts": 0}})
                return _FakeResp({"counts": {"posts": 10}})
            if "posts.json" in url:
                called_posts_queries.append(tags_q)
                return _FakeResp([])
            return _FakeResp([])

        wanderer._throttled_get = _fake_get  # type: ignore[method-assign]
        src = DanbooruSource()
        resolver = default_tag_resolver()

        async def _run_tiers() -> list[str]:
            seen_q: list[str] = []
            for p in range(1, 8):
                _, q = await src.fetch_page(
                    wanderer,
                    None,  # type: ignore[arg-type]
                    positive_tags=["white_hair", "red_eyes"],
                    negative_tags=[],
                    page=p,
                    limit=24,
                    resolver=resolver,
                    random_page=True,
                )
                seen_q.append(q)
            return seen_q

        seq = asyncio.run(_run_tiers())
        self.assertEqual(
            seq,
            [
                "white_hair red_eyes score:>=256",
                "white_hair red_eyes score:>=256",
                "white_hair red_eyes score:>=64",
                "white_hair red_eyes score:>=32",
                "white_hair red_eyes score:>=16",
                "white_hair red_eyes score:>=16",
                "white_hair red_eyes score:>=16",
            ],
        )
        self.assertEqual(len(called_posts_queries), 5)

        # 全部分数档位均为 0 帖时仍返回最后尝试的 query_str 并标记耗尽，便于日志输出实际检索词
        w_zero = BooruWanderer({})
        w_zero._danbooru_alias_cache.update({"rare_tag_xyz": "rare_tag_xyz"})

        async def _fake_zero_get(client, url, *, params=None, **kwargs):
            if "counts/posts.json" in url:
                return _FakeResp({"counts": {"posts": 0}})
            return _FakeResp([])

        w_zero._throttled_get = _fake_zero_get  # type: ignore[method-assign]
        zero_items, zero_q = asyncio.run(
            src.fetch_page(
                w_zero,
                None,  # type: ignore[arg-type]
                positive_tags=["rare_tag_xyz"],
                negative_tags=[],
                page=1,
                limit=24,
                resolver=resolver,
                random_page=True,
            )
        )
        self.assertEqual(zero_items, [])
        self.assertEqual(zero_q, "rare_tag_xyz score:>=16")
        self.assertTrue(w_zero.is_site_exhausted("danbooru"))

    def test_reset_app_settings_preserves_storage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "app_settings.json")
            update_app_settings(
                {
                    "preferences": {"theme": "dark_contrast", "auto_start": True, "confirm_before_delete": False},
                    "ui_state": {"sidebar_width": 380, "gallery_sort_by": "name_asc"},
                },
                path=cfg_path,
            )
            before = load_app_settings(cfg_path)
            self.assertEqual(before["preferences"]["theme"], "dark_contrast")
            after = reset_app_settings(cfg_path)
            self.assertEqual(after["preferences"]["theme"], DEFAULT_APP_SETTINGS["preferences"]["theme"])
            self.assertFalse(after["preferences"]["auto_start"])
            self.assertEqual(after["ui_state"]["sidebar_width"], DEFAULT_APP_SETTINGS["ui_state"]["sidebar_width"])
            self.assertEqual(after["storage"], before["storage"])

    def test_multidialect_tag_resolver_and_pixiv_strict_or(self) -> None:
        from unittest.mock import patch
        import plugins.hunter.sources as hunter_sources
        import plugins.hunter.sources.danbooru as danbooru_mod
        import plugins.hunter.tag_lexicon_cache as lex_cache_mod
        import plugins.hunter.tag_resolver as tag_resolver_mod
        import plugins.hunter.wanderer as wanderer_mod
        from plugins.hunter.chat_service import apply_policy_diff
        from plugins.hunter.sources.pixiv import compile_pixiv_query_word
        from plugins.hunter.tag_resolver import TagResolver

        # 0. 零硬编码校验：内置静态词表文件与代码硬编码别名均已彻底清除
        builtin_json = os.path.join(
            os.path.dirname(tag_resolver_mod.__file__), "tag_lexicon_builtin.json"
        )
        self.assertFalse(os.path.exists(builtin_json))
        self.assertFalse(hasattr(lex_cache_mod, "BUILTIN_CONCEPT_LEXICON"))
        self.assertFalse(hasattr(lex_cache_mod, "_BUILTIN_REVERSE_INDEX"))
        self.assertFalse(hasattr(lex_cache_mod, "_load_builtin_concept_lexicon"))
        self.assertFalse(hasattr(tag_resolver_mod, "BUILTIN_CONCEPT_LEXICON"))
        self.assertFalse(hasattr(danbooru_mod, "DANBOORU_LOCAL_ALIASES"))
        self.assertFalse(hasattr(hunter_sources, "DANBOORU_LOCAL_ALIASES"))
        self.assertFalse(hasattr(wanderer_mod, "DANBOORU_LOCAL_ALIASES"))
        self.assertEqual(danbooru_mod.DanbooruSource.capabilities.dialects, ("danbooru",))
        self.assertEqual(hunter_sources.PixivSource.capabilities.dialects, ("pixiv",))

        v2_session_lexicon = {
            "white_hair": {
                "danbooru": ["white_hair"],
                "pixiv": ["白髪", "白发"],
                "zh": ["白发", "白毛"],
                "fallback": {"danbooru": ["grey_hair"], "pixiv": ["銀髪"]},
            },
            "loli": {
                "danbooru": ["loli"],
                "pixiv": ["ロリ"],
                "zh": ["萝莉"],
                "fallback": {"danbooru": [], "pixiv": []},
            },
            "comic": {
                "danbooru": ["comic"],
                "pixiv": ["漫画"],
                "zh": ["漫画"],
                "fallback": {"danbooru": [], "pixiv": []},
            },
        }

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, "lexicon_cache.json")
            resolver = TagResolver(cache_path=cache_path)

            # 0.5 空缓存时不做硬编码翻译（仅做原词回退）
            self.assertEqual(resolver.resolve_for_dialects("white_hair", ("pixiv",)), ["white hair"])

            # 1. Pixiv 主查询仅使用严格同义词 OR 组合，不混入 fallback 近义词 銀髪
            q_strict = compile_pixiv_query_word(
                ["white_hair", "loli"],
                ["comic"],
                resolver=resolver,
                session_lexicon=v2_session_lexicon,
                include_fallback=False,
            )
            self.assertIn("白髪", q_strict)
            self.assertIn("白发", q_strict)
            self.assertIn("OR", q_strict)
            self.assertIn("ロリ", q_strict)
            self.assertNotIn("銀髪", q_strict)

            # 2. 无结果降级时才启用 fallback.pixiv 近义词 銀髪
            q_fb = compile_pixiv_query_word(
                ["white_hair"],
                [],
                resolver=resolver,
                session_lexicon=v2_session_lexicon,
                include_fallback=True,
            )
            self.assertIn("銀髪", q_fb)

            # 2.5 悬浮预览改为展示 Danbooru: ... · Pixiv: ...
            preview = resolver.build_tag_preview("white_hair", session_lexicon=v2_session_lexicon)
            self.assertIn("Danbooru: white_hair", preview)
            self.assertIn("Pixiv: 白髪 / 白发", preview)
            self.assertIn("降级扩词: 銀髪", preview)

            # 3. 跨语言黑名单过滤（由会话/动态学习词表驱动）
            pixiv_ok = BooruCandidate(
                source_site="pixiv",
                source_work_id="p1",
                source_url="https://www.pixiv.net/artworks/p1",
                title="p1",
                artist_name="a",
                preview_url="https://i.pximg.net/p.jpg",
                original_url="https://i.pximg.net/o.jpg",
                tags=["白髪", "ロリ", "オリジナル"],
                score=0,
                width=1200,
                height=1600,
                published_at=0,
            )

            pixiv_comic = BooruCandidate(**{**pixiv_ok.__dict__, "tags": ["白髪", "漫画"]})
            ok_comic, rej_reason = evaluate_candidate_precheck(
                pixiv_comic,
                positive_tags=["white_hair"],
                negative_tags=[],
                global_exclude_tags=["comic", "sketch"],
                session_lexicon=v2_session_lexicon,
                tag_resolver=resolver,
            )
            self.assertFalse(ok_comic)
            self.assertTrue(rej_reason.startswith("excluded_tag:"))

            # 4. 新对话产生的 AI 映射优先覆盖/前置旧词条（覆盖会话与 v2 缓存）
            old_policy = {
                "positive_tags": ["1girl"],
                "negative_tags": [],
                "pinned_tags": [],
                "tag_lexicon": {
                    "1girl": {
                        "danbooru": ["girl"],
                        "pixiv": ["旧词"],
                        "zh": ["旧女孩"],
                        "fallback": {"danbooru": [], "pixiv": ["旧扩词"]},
                    }
                },
            }
            resolver.cache.merge_lexicon(old_policy["tag_lexicon"])
            with patch("plugins.hunter.chat_service.default_tag_resolver", return_value=resolver):
                nxt_override, _ = apply_policy_override(
                    old_policy,
                    {
                        "positive_tags": ["1girl"],
                        "negative_tags": [],
                        "tag_lexicon": {
                            "1girl": {
                                "danbooru": ["1girl"],
                                "pixiv": ["女の子", "少女"],
                                "zh": ["女孩", "少女"],
                                "fallback": {"danbooru": [], "pixiv": ["美少女"]},
                            }
                        },
                    },
                )
                self.assertEqual(nxt_override["tag_lexicon"]["1girl"]["danbooru"], ["1girl"])
                self.assertEqual(nxt_override["tag_lexicon"]["1girl"]["pixiv"], ["女の子", "少女"])
                self.assertEqual(nxt_override["tag_lexicon"]["1girl"]["zh"][0], "女孩")
                self.assertEqual(nxt_override["tag_lexicon"]["1girl"]["fallback"]["pixiv"], ["美少女"])

                # 持久化缓存应升级为 version=2，且新词覆盖旧词
                with open(cache_path, "r", encoding="utf-8") as f:
                    saved_cache = json.load(f)
                self.assertEqual(saved_cache["version"], 2)
                self.assertEqual(saved_cache["entries"]["1girl"]["danbooru"], ["1girl"])
                self.assertEqual(saved_cache["entries"]["1girl"]["pixiv"], ["女の子", "少女"])

                # apply_policy_diff 同样优先覆盖旧词条
                nxt_diff, _ = apply_policy_diff(
                    nxt_override,
                    {
                        "tag_lexicon": {
                            "1girl": {
                                "danbooru": ["1girl"],
                                "pixiv": ["美少女"],
                                "zh": ["美少女"],
                                "fallback": {"danbooru": [], "pixiv": ["女の子"]},
                            }
                        }
                    },
                )
                self.assertEqual(nxt_diff["tag_lexicon"]["1girl"]["pixiv"], ["美少女"])
                self.assertEqual(nxt_diff["tag_lexicon"]["1girl"]["zh"][0], "美少女")

    def test_deferred_original_download_and_promote(self) -> None:
        from core.db import MediaDatabase
        from plugins.hunter.promote_service import promote_candidate_to_library
        from plugins.hunter.wanderer import BooruWanderer

        with tempfile.TemporaryDirectory() as tmp:
            store = HunterSessionStore(os.path.join(tmp, "hunter_sessions.db"))
            hdb = MediaDatabase(os.path.join(tmp, "hunter.db"))
            try:
                sess = store.create_session(policy={"positive_tags": ["white_hair"]})
                wanderer = BooruWanderer({})
                cand = BooruCandidate(
                    source_site="pixiv",
                    source_work_id="998877",
                    source_url="https://www.pixiv.net/artworks/998877",
                    title="white_hair_art",
                    artist_name="painter",
                    preview_url="https://i.pximg.net/c/600x1200_90/img-master/p0_master1200.jpg",
                    original_url="https://i.pximg.net/img-original/p0.png",
                    tags=["白髪"],
                    score=0,
                    width=1600,
                    height=2200,
                    published_at=0,
                )
                prev_bytes = _make_rich_image_bytes((128, 128))
                stg_path = wanderer.save_preview_to_staging(
                    cand, prev_bytes, os.path.join(tmp, "staging"), score=256
                )
                self.assertIsNotNone(stg_path)
                assert stg_path is not None
                self.assertTrue(os.path.basename(stg_path).startswith("256_"))
                self.assertIn("_preview.", os.path.basename(stg_path))

                saved_cand = store.add_candidate(
                    sess["id"],
                    {
                        "source_site": cand.source_site,
                        "source_work_id": cand.source_work_id,
                        "source_url": cand.source_url,
                        "title": cand.title,
                        "staging_path": stg_path,
                        "preview_url": cand.preview_url,
                        "original_url": cand.original_url,
                        "width": cand.width,
                        "height": cand.height,
                    },
                )
                self.assertEqual(saved_cand["original_url"], cand.original_url)

                # 入库时传入按需下载的原图字节，自动清理 _preview 暂存文件并以不含网站前缀的文件名落盘
                orig_bytes = _make_rich_image_bytes((320, 320))
                res = promote_candidate_to_library(
                    store=store,
                    session=sess,
                    candidate=saved_cand,
                    plugin_dir=tmp,
                    plugin_cfg={"paths": {"library_path": os.path.join(tmp, "lib")}},
                    hunter_db=hdb,
                    also_favorite=True,
                    original_bytes=orig_bytes,
                    original_ext=".jpg",
                )
                self.assertTrue(res["downloaded_original"])
                self.assertTrue(os.path.isfile(res["dest_path"]))
                self.assertEqual(os.path.basename(res["dest_path"]), "998877.jpg")
                self.assertFalse(os.path.isfile(stg_path))
                self.assertEqual(res["candidate"]["staging_path"], res["dest_path"])
            finally:
                store.close_all()
                hdb.close_all()

    def test_candidate_order_and_tag_pairs(self) -> None:
        from plugins.hunter.sources.base import select_positive_tag_pair
        from plugins.hunter.sources.pixiv import compile_pixiv_query_word
        from plugins.hunter.tag_resolver import TagResolver

        # 1. 新加入待审核区的候选应排在列表最后（按 id 升序返回）
        with tempfile.TemporaryDirectory() as tmp:
            store = HunterSessionStore(os.path.join(tmp, "hunter_sessions.db"))
            try:
                sess = store.create_session(policy={"positive_tags": ["white_hair"]})
                c1 = store.add_candidate(sess["id"], {"source_site": "danbooru", "source_work_id": "101", "title": "first"})
                c2 = store.add_candidate(sess["id"], {"source_site": "danbooru", "source_work_id": "102", "title": "second"})
                c3 = store.add_candidate(sess["id"], {"source_site": "danbooru", "source_work_id": "103", "title": "third"})
                items = store.list_candidates(sess["id"], decision="pending")
                self.assertEqual([x["id"] for x in items], [c1["id"], c2["id"], c3["id"]])
            finally:
                store.close_all()

        # 2. 正向标签最多按两项排列组合轮询，且不将负面标签拼入站点检索式
        tags4 = ["white_hair", "red_eyes", "loli", "maid"]
        seen_pairs: list[tuple[list[str], int]] = [select_positive_tag_pair(tags4, p) for p in range(1, 8)]
        self.assertTrue(all(len(pair) == 2 for pair, _ in seen_pairs))
        # C(4, 2) = 6 组均在站点第 1 页轮询，第 7 次回到第 1 组并翻至第 2 页
        self.assertEqual([sp for _, sp in seen_pairs[:6]], [1, 1, 1, 1, 1, 1])
        self.assertEqual(seen_pairs[6], (seen_pairs[0][0], 2))
        self.assertEqual(len({tuple(pair) for pair, _ in seen_pairs[:6]}), 6)

        with tempfile.TemporaryDirectory() as tmp:
            resolver = TagResolver(cache_path=os.path.join(tmp, "lex.json"))
            v2_lex = {
                "white_hair": {"danbooru": ["white_hair"], "pixiv": ["白髪"], "zh": ["白发"]},
                "loli": {"danbooru": ["loli"], "pixiv": ["ロリ"], "zh": ["萝莉"]},
                "maid": {"danbooru": ["maid"], "pixiv": ["メイド"], "zh": ["女仆"]},
            }
            q = compile_pixiv_query_word(
                ["white_hair", "loli", "maid"],
                ["comic", "mecha"],
                resolver=resolver,
                session_lexicon=v2_lex,
                include_fallback=False,
                max_concepts=3,
            )
            self.assertNotIn("-漫画", q)
            self.assertNotIn("-comic", q.lower())
            self.assertNotIn("-mecha", q.lower())
            # 最多只包含 2 个正向概念
            self.assertIn("白髪", q)
            self.assertIn("ロリ", q)
            self.assertNotIn("メイド", q)

    def test_compressed_urls_no_thumbnails_and_clean_library_filenames(self) -> None:
        from core.db import MediaDatabase
        from plugins.hunter.promote_service import promote_candidate_to_library
        from plugins.hunter.sources.danbooru import parse_danbooru_posts
        from plugins.hunter.sources.pixiv import parse_pixiv_search_items

        # 1. Danbooru 使用 large_file_url 压缩图，绝不使用 preview_file_url 缩略图
        dan = parse_danbooru_posts(
            [
                {
                    "id": 7001,
                    "file_url": "https://cdn.donmai.us/original/7001.png",
                    "large_file_url": "https://cdn.donmai.us/sample/sample-7001.jpg",
                    "preview_file_url": "https://cdn.donmai.us/180x180/7001.jpg",
                    "file_ext": "png",
                    "tag_string": "white_hair",
                    "score": 50,
                    "image_width": 1600,
                    "image_height": 2000,
                }
            ]
        )
        self.assertEqual(dan[0].preview_url, "https://cdn.donmai.us/sample/sample-7001.jpg")
        self.assertEqual(dan[0].review_url, dan[0].preview_url)

        # 2. Pixiv 无论 custom-thumb 还是 img-master square1200，均转为 1200px master1200 压缩图
        px = parse_pixiv_search_items(
            {
                "illustManga": {
                    "data": [
                        {
                            "id": "88001",
                            "title": "t1",
                            "userName": "u1",
                            "illustType": 0,
                            "aiType": 1,
                            "width": 1400,
                            "height": 2000,
                            "url": "https://i.pximg.net/c/250x250_80_a2/img-master/img/2026/01/01/88001_p0_square1200.jpg",
                            "tags": ["白髪"],
                        }
                    ]
                }
            }
        )
        self.assertEqual(
            px[0].preview_url,
            "https://i.pximg.net/img-master/img/2026/01/01/88001_p0_master1200.jpg",
        )
        self.assertNotIn("/c/250x250", px[0].preview_url)

        # 3. 兜底以压缩图入库时也不带评分前缀和网站名称前缀
        with tempfile.TemporaryDirectory() as tmp:
            store = HunterSessionStore(os.path.join(tmp, "hunter_sessions.db"))
            hdb = MediaDatabase(os.path.join(tmp, "hunter.db"))
            try:
                sess = store.create_session(policy={"positive_tags": ["white_hair"]})
                stg_dir = os.path.join(tmp, "staging")
                os.makedirs(stg_dir, exist_ok=True)
                stg_path = os.path.join(stg_dir, "0.9123_danbooru_7001_preview.jpg")
                with open(stg_path, "wb") as f:
                    f.write(_make_rich_image_bytes((128, 128)))
                cand = store.add_candidate(
                    sess["id"],
                    {
                        "source_site": "danbooru",
                        "source_work_id": "7001",
                        "staging_path": stg_path,
                    },
                )
                res = promote_candidate_to_library(
                    store=store,
                    session=sess,
                    candidate=cand,
                    plugin_dir=tmp,
                    plugin_cfg={"paths": {"library_path": os.path.join(tmp, "lib")}},
                    hunter_db=hdb,
                )
                self.assertEqual(os.path.basename(res["dest_path"]), "7001.jpg")
            finally:
                store.close_all()
                hdb.close_all()

    def test_library_dedup_index_blocks_imported_works(self) -> None:
        from core.db import MediaDatabase
        from plugins.hunter.plugin_runner import LibraryDedupIndex

        with tempfile.TemporaryDirectory() as tmp:
            hdb_path = os.path.join(tmp, "hunter.db")
            pdb_path = os.path.join(tmp, "pixiv.db")
            lib_root = os.path.join(tmp, "library")
            os.makedirs(os.path.join(lib_root, "hunter_danbooru"), exist_ok=True)
            with open(os.path.join(lib_root, "hunter_danbooru", "889900.jpg"), "wb") as f:
                f.write(b"fake")

            hdb = MediaDatabase(hdb_path)
            pdb = MediaDatabase(pdb_path)
            try:
                hdb.upsert_crawled_works_batch(
                    [
                        {
                            "work_id": "safebooru_12345",
                            "source": "hunter",
                            "creator_handle": "hunter_safebooru",
                            "creator_display_name": "hunter_safebooru",
                            "library_root": lib_root,
                            "title": "imported",
                            "source_url": "https://safebooru.org/index.php?page=post&s=view&id=12345",
                            "media_files": [{"media_index": 0, "rel_path": "hunter_safebooru/12345.jpg"}],
                        }
                    ]
                )
                pdb.upsert_crawled_works_batch(
                    [
                        {
                            "work_id": "99887766",
                            "source": "pixiv",
                            "creator_handle": "artist_a",
                            "creator_display_name": "artist_a",
                            "library_root": lib_root,
                            "title": "pixiv_art",
                            "source_url": "https://www.pixiv.net/artworks/99887766",
                            "media_files": [{"media_index": 0, "rel_path": "artist_a/99887766_p0.jpg"}],
                        }
                    ]
                )

                dedup = LibraryDedupIndex(
                    hunter_db_path=hdb_path,
                    pixiv_db_path=pdb_path,
                    library_root=lib_root,
                    refresh_interval_sec=0.0,
                )
                self.assertTrue(dedup.is_imported("safebooru", "12345"))
                self.assertTrue(
                    dedup.is_imported(
                        "safebooru",
                        "other_id",
                        "https://safebooru.org/index.php?page=post&s=view&id=12345",
                    )
                )
                self.assertTrue(dedup.is_imported("pixiv", "99887766"))
                self.assertTrue(dedup.is_imported("danbooru", "889900"))
                self.assertFalse(dedup.is_imported("danbooru", "111222"))
            finally:
                hdb.close_all()
                pdb.close_all()

    def test_sync_delete_staging_on_session_removal(self) -> None:
        from core.routes.hunter import cleanup_session_folders

        with tempfile.TemporaryDirectory() as tmp:
            staging_dir = os.path.join(tmp, "data", "staging", "s1")
            os.makedirs(staging_dir, exist_ok=True)
            with open(os.path.join(staging_dir, "tmp.jpg"), "wb") as f:
                f.write(b"x")

            removed = cleanup_session_folders(
                tmp,
                "s1",
                {"title": "白毛测试", "stats": {}},
            )
            self.assertFalse(os.path.exists(staging_dir))
            self.assertGreaterEqual(len(removed), 1)

    def test_hunter_multilingual_lexicon_in_global_search(self) -> None:
        import json
        from core.db import MediaDatabase
        from core.tag_dict import TagTranslationDictionary, set_default_tag_dict_for_test

        with tempfile.TemporaryDirectory() as tmp:
            lex_path = os.path.join(tmp, "tag_lexicon_cache.json")
            with open(lex_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "version": 2,
                        "entries": {
                            "white_hair": {
                                "danbooru": ["white_hair"],
                                "pixiv": ["白髪", "白发"],
                                "zh": ["白发", "白毛"],
                                "fallback": {"danbooru": ["grey_hair"], "pixiv": ["銀髪"]},
                            },
                            "starry_cloak": {
                                "danbooru": ["starry_cloak"],
                                "pixiv": ["星空マント"],
                                "zh": ["星空披风"],
                                "fallback": {"danbooru": [], "pixiv": []},
                            },
                        },
                    },
                    f,
                    ensure_ascii=False,
                )

            tdict = TagTranslationDictionary(
                file_path=os.path.join(tmp, "tag_translations.json"),
                hunter_lexicon_path=lex_path,
            )
            prev = set_default_tag_dict_for_test(tdict)
            db = MediaDatabase(os.path.join(tmp, "test.db"))
            try:
                # 1. 动态学习 v2 表：搜索中文「白毛」应扩展出白髪与 white_hair
                exp_wh = tdict.expand_search_terms("白毛")
                self.assertIn("白髪", exp_wh)
                self.assertIn("white_hair", exp_wh)

                # 2. 动态学习 v2 表：搜索「星空披风」应扩展出「星空マント」与「starry_cloak」
                exp_sc = tdict.expand_search_terms("星空披风")
                self.assertIn("星空マント", exp_sc)
                self.assertIn("starry_cloak", exp_sc)

                # 3. 全局检索（自由文本、#标签、自动补全）均能跨语命中
                db.upsert_crawled_works_batch(
                    [
                        {
                            "work_id": "w_jp",
                            "source": "pixiv",
                            "creator_handle": "p1",
                            "creator_display_name": "p1",
                            "library_root": tmp,
                            "title": "art1",
                            "media_files": [{"media_index": 0, "rel_path": "p1/w_jp.jpg"}],
                            "tags": [{"name": "白髪"}, {"name": "星空マント"}],
                        },
                        {
                            "work_id": "w_booru",
                            "source": "hunter",
                            "creator_handle": "hunter_danbooru",
                            "creator_display_name": "hunter_danbooru",
                            "library_root": tmp,
                            "title": "art2",
                            "media_files": [{"media_index": 0, "rel_path": "hunter_danbooru/w_booru.jpg"}],
                            "tags": [{"name": "white_hair"}],
                        },
                    ]
                )

                res_free = db.query_works_stream(query="白毛")
                self.assertEqual({it["work_id"] for it in res_free["items"]}, {"w_jp", "w_booru"})

                res_hash = db.query_works_stream(query="#星空披风")
                self.assertEqual([it["work_id"] for it in res_hash["items"]], ["w_jp"])

                sug = db.query_search_suggestions("白毛")
                sug_names = {t["name"] for t in sug["tags"]}
                self.assertIn("白髪", sug_names)
                self.assertIn("white_hair", sug_names)
            finally:
                set_default_tag_dict_for_test(prev)
                db.close_all()

    def test_exact_total_count_random_pagination_and_persistence(self) -> None:
        from plugins.hunter.wanderer import BooruWanderer

        w = BooruWanderer({})
        picked: list[int] = []
        for _ in range(5):
            p = w.pick_random_page("danbooru", "white_hair order:score", 5)
            self.assertIsNotNone(p)
            assert p is not None
            self.assertTrue(1 <= p <= 5)
            picked.append(p)
        # 无放回抽样应覆盖全部 5 页且不重复、不越界，抽尽后返回 None
        self.assertEqual(sorted(picked), [1, 2, 3, 4, 5])
        self.assertIsNone(w.pick_random_page("danbooru", "white_hair order:score", 5))

        # 导出并在新实例（模拟重启捕猎）恢复后，跳过已访问页并立即命中剩余页
        w2 = BooruWanderer({})
        w2.set_total_pages("pixiv", "白髪", 10)
        p1 = w2.pick_random_page("pixiv", "白髪", 10)
        p2 = w2.pick_random_page("pixiv", "白髪", 10)
        assert p1 is not None and p2 is not None
        exported = w2.export_page_state()

        w3 = BooruWanderer({})
        w3.load_page_state(exported)
        self.assertEqual(w3.get_cached_total_pages("pixiv", "白髪"), 10)
        rest = []
        for _ in range(8):
            nxt = w3.pick_random_page("pixiv", "白髪", 10)
            self.assertIsNotNone(nxt)
            assert nxt is not None
            self.assertNotIn(nxt, {p1, p2})
            rest.append(nxt)
        self.assertEqual(sorted([p1, p2] + rest), list(range(1, 11)))
        self.assertIsNone(w3.pick_random_page("pixiv", "白髪", 10))

    def test_hunter_scan_no_orphan_and_self_heal_and_invalid_original_fallback(self) -> None:
        from core.db import MediaDatabase
        from plugins.hunter.promote_service import promote_candidate_to_library
        from tools.migrations import __path__ as _mig_pkg  # noqa: F401
        import importlib

        mig010 = importlib.import_module("tools.migrations.010_fix_hunter_orphaned_works")

        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = os.path.join(tmp, "plugins", "hunter")
            lib_root = os.path.join(plugin_dir, "data", "library")
            os.makedirs(lib_root, exist_ok=True)
            staging_dir = os.path.join(plugin_dir, "data", "staging", "s1")
            os.makedirs(staging_dir, exist_ok=True)

            store = HunterSessionStore(os.path.join(plugin_dir, "data", "hunter_sessions.db"))
            hdb_path = os.path.join(plugin_dir, "data", "hunter.db")
            hdb = MediaDatabase(hdb_path)
            try:
                sess = store.create_session(title="test_scan")
                # 1. 构造有效暂存预览图 + 无效 HTML 原图字节，验证入库自动回退到有效暂存图而非写入坏文件
                stg_path = os.path.join(staging_dir, "danbooru_7614608_preview.jpg")
                with open(stg_path, "wb") as f:
                    f.write(_make_rich_image_bytes((320, 480)))
                cand = store.add_candidate(
                    sess["id"],
                    {
                        "source_site": "danbooru",
                        "source_work_id": "7614608",
                        "source_url": "https://danbooru.donmai.us/posts/7614608",
                        "title": "danbooru_7614608",
                        "preview_url": "https://example.com/p.jpg",
                        "original_url": "https://example.com/o.jpg",
                        "staging_path": stg_path,
                        "width": 320,
                        "height": 480,
                        "suggested_tags": ["silver_hair"],
                    },
                )
                out = promote_candidate_to_library(
                    store=store,
                    session=sess,
                    candidate=cand,
                    plugin_dir=plugin_dir,
                    plugin_cfg={"paths": {"library_path": lib_root}, "runtime": {"write_session_tags": True}},
                    hunter_db=hdb,
                    also_favorite=True,
                    original_bytes=b"<html><body>403 Forbidden</body></html>",
                    original_ext=".jpg",
                )
                self.assertFalse(out["downloaded_original"])
                wid = out["work_row_id"]
                self.assertIsNotNone(wid)
                assert wid is not None

                # 2. 执行全库扫描，验证不会新建无前缀重复作品，也不窃取 media_files
                hdb.scan_library_folder("hunter", lib_root, probe_dimensions=True)
                conn = hdb._get_conn()
                works_rows = conn.execute("SELECT id, work_id, is_favorite FROM works WHERE source = 'hunter'").fetchall()
                self.assertEqual(len(works_rows), 1)
                self.assertEqual(works_rows[0]["work_id"], "danbooru_7614608")
                self.assertEqual(int(works_rows[0]["is_favorite"]), 1)
                resolved = hdb.resolve_media_path_by_work(wid, 0)
                self.assertIsNotNone(resolved)
                assert resolved is not None
                self.assertTrue(os.path.isfile(resolved["full_path"]))

                # 3. 模拟历史已被旧扫描器破坏的错位数据（原作品空壳 + 无前缀重复作品持有 media_files），验证再次扫描自愈
                cid_row = conn.execute("SELECT id FROM creators WHERE handle = 'hunter_danbooru'").fetchone()
                cid = int(cid_row["id"])
                cur = conn.execute(
                    """
                    INSERT INTO works(
                        source, work_id, source_url, creator_id, author_handle, author_name,
                        published_at, crawled_at, media_count, has_video, cover_rel_path,
                        cover_type, cover_width, cover_height,
                        cover_duration_ms, cover_file_size
                    ) VALUES ('hunter', '7614608', '', ?, 'hunter_danbooru', '捕猎图集 · DANBOORU',
                              0, 0, 1, 0, 'hunter_danbooru/7614608.jpg', 'image', 1000, 1000, 0, 100)
                    """,
                    (cid,),
                )
                dup_wid = int(cur.lastrowid)
                conn.execute("UPDATE media_files SET work_id = ? WHERE work_id = ?", (dup_wid, wid))
                conn.commit()
                hdb._invalidate_media_path_cache(wid)
                self.assertIsNone(hdb.resolve_media_path_by_work(wid, 0))

                hdb.scan_library_folder("hunter", lib_root, probe_dimensions=True)
                healed_rows = conn.execute("SELECT id, work_id FROM works WHERE source = 'hunter'").fetchall()
                self.assertEqual(len(healed_rows), 1)
                self.assertEqual(healed_rows[0]["work_id"], "danbooru_7614608")
                self.assertIsNotNone(hdb.resolve_media_path_by_work(wid, 0))

                # 4. 验证迁移脚本 010 在无错位时幂等跳过，在存在错位时自动备份并归并
                res_skip = mig010.migrate(tmp)
                self.assertTrue(res_skip["skipped"])
                self.assertEqual(res_skip["repaired_works"], 0)

                cur2 = conn.execute(
                    """
                    INSERT INTO works(
                        source, work_id, source_url, creator_id, author_handle, author_name,
                        published_at, crawled_at, media_count, has_video, cover_rel_path,
                        cover_type, cover_width, cover_height,
                        cover_duration_ms, cover_file_size
                    ) VALUES ('hunter', '7614608', '', ?, 'hunter_danbooru', '捕猎图集 · DANBOORU',
                              0, 0, 1, 0, 'hunter_danbooru/7614608.jpg', 'image', 1000, 1000, 0, 100)
                    """,
                    (cid,),
                )
                dup_wid2 = int(cur2.lastrowid)
                conn.execute("UPDATE media_files SET work_id = ? WHERE work_id = ?", (dup_wid2, wid))
                conn.commit()
                hdb.close_all()

                res_mig = mig010.migrate(tmp)
                self.assertFalse(res_mig["skipped"])
                self.assertEqual(res_mig["repaired_works"], 1)
                self.assertEqual(res_mig["removed_duplicates"], 1)
                self.assertTrue(os.path.isdir(res_mig["backup_dir"]))

                hdb2 = MediaDatabase(hdb_path)
                try:
                    self.assertIsNotNone(hdb2.resolve_media_path_by_work(wid, 0))
                    cnt = hdb2._get_conn().execute("SELECT COUNT(*) FROM works WHERE source = 'hunter'").fetchone()[0]
                    self.assertEqual(int(cnt), 1)
                finally:
                    hdb2.close_all()
            finally:
                hdb.close_all()
                store.close_all()

    def test_migration_015_reset_hunter_tag_lexicon_backup_and_idempotent(self) -> None:
        import importlib
        import sqlite3

        mig015 = importlib.import_module("tools.migrations.015_reset_hunter_tag_lexicon")

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "plugins", "hunter", "data")
            os.makedirs(data_dir, exist_ok=True)
            cache_path = os.path.join(data_dir, "tag_lexicon_cache.json")
            db_path = os.path.join(data_dir, "hunter_sessions.db")

            # 写入旧版 v1 缓存
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "version": 1,
                        "entries": {
                            "white_hair": {
                                "booru": ["white_hair"],
                                "jp": ["白髪"],
                                "zh": ["白发"],
                                "en": ["white hair"],
                            }
                        },
                    },
                    f,
                    ensure_ascii=False,
                )

            # 创建包含旧版 tag_lexicon、标签、消息与候选的会话库
            store = HunterSessionStore(db_path)
            try:
                sess = store.create_session(title="legacy_sess")
                sid = sess["id"]
                store.add_message(sid, "user", "我要白发")
                store.add_candidate(
                    sid,
                    {"source_site": "danbooru", "source_work_id": "555", "title": "keep_me"},
                )
            finally:
                store.close_all()

            # 直接在 DB 注入旧版 v1 policy_json
            legacy_policy = {
                "positive_tags": ["white_hair", "1girl"],
                "negative_tags": ["comic"],
                "pinned_tags": ["white_hair"],
                "tag_lexicon": {
                    "white_hair": {
                        "booru": ["white_hair"],
                        "jp": ["白髪"],
                        "zh": ["白发"],
                        "en": ["white hair"],
                    }
                },
                "run_constraints": {"target_keep_count": 30, "min_score": 50},
            }
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    "UPDATE hunt_sessions SET policy_json = ? WHERE id = ?",
                    (json.dumps(legacy_policy, ensure_ascii=False), sid),
                )
                conn.commit()
            finally:
                conn.close()

            # 首次执行迁移：创建 7 天备份、重建空 v2 缓存、清理会话旧 tag_lexicon 并保留业务数据
            res1 = mig015.migrate(tmp)
            self.assertFalse(res1["skipped"])
            self.assertTrue(res1["reset_cache"])
            self.assertEqual(res1["cleaned_sessions"], 1)
            self.assertIsNotNone(res1["backup_dir"])
            assert res1["backup_dir"] is not None
            self.assertTrue(os.path.isfile(os.path.join(res1["backup_dir"], "manifest.json")))
            self.assertTrue(
                os.path.isfile(os.path.join(res1["backup_dir"], "files", "plugins", "hunter", "data", "tag_lexicon_cache.json"))
            )
            self.assertTrue(
                os.path.isfile(os.path.join(res1["backup_dir"], "files", "plugins", "hunter", "data", "hunter_sessions.db"))
            )

            with open(cache_path, "r", encoding="utf-8") as f:
                new_cache = json.load(f)
            self.assertEqual(new_cache["version"], 2)
            self.assertEqual(new_cache["entries"], {})

            store2 = HunterSessionStore(db_path)
            try:
                after_sess = store2.get_session(sid)
                assert after_sess is not None
                self.assertEqual(after_sess["policy"]["tag_lexicon"], {})
                self.assertEqual(after_sess["policy"]["positive_tags"], ["white_hair", "1girl"])
                self.assertEqual(after_sess["policy"]["negative_tags"], ["comic"])
                self.assertEqual(after_sess["policy"]["pinned_tags"], ["white_hair"])
                self.assertEqual(after_sess["policy"]["run_constraints"]["min_score"], 50)
                self.assertEqual(len(store2.list_messages(sid)), 1)
                self.assertEqual(len(store2.list_candidates(sid)), 1)
            finally:
                store2.close_all()

            # 第二次执行迁移：严格幂等跳过且不产生多余备份
            res2 = mig015.migrate(tmp)
            self.assertTrue(res2["skipped"])
            self.assertFalse(res2["reset_cache"])
            self.assertEqual(res2["cleaned_sessions"], 0)
            self.assertIsNone(res2["backup_dir"])

            # 写入新 v2 映射后再执行：依然幂等跳过，不误删新学习的 v2 数据
            v2_entry = {
                "1girl": {
                    "danbooru": ["1girl"],
                    "pixiv": ["女の子", "少女"],
                    "zh": ["女孩"],
                    "fallback": {"danbooru": [], "pixiv": ["美少女"]},
                }
            }
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump({"version": 2, "entries": v2_entry}, f, ensure_ascii=False)
            store3 = HunterSessionStore(db_path)
            try:
                store3.update_session(sid, {"policy": {"tag_lexicon": v2_entry}})
            finally:
                store3.close_all()

            res3 = mig015.migrate(tmp)
            self.assertTrue(res3["skipped"])
            with open(cache_path, "r", encoding="utf-8") as f:
                kept_cache = json.load(f)
            self.assertEqual(kept_cache["entries"], v2_entry)


if __name__ == "__main__":
    unittest.main()
