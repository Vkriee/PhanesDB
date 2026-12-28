# @role: 自然语言转标签搜图词库索引、Tool Calling、白名单校验与 SQLite 布尔检索离线单测
"""自然语言转标签搜图（词库索引、Tool Calling、白名单校验、SQLite 布尔检索与配置脱敏）离线单测。"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest

import httpx

from core.app_config import (
    SECRET_MASK_SENTINEL,
    load_app_settings,
    mask_plugins_global_for_display,
    save_app_settings,
    update_app_settings,
)
from core.db import MediaDatabase, MultiSourceDatabaseHub
from core.db.search_expr import parse_search_query
from core.llm.client import AsyncLlmClient, LlmConfig, LlmConfigError
from core.nl_search import (
    NlTagSearchError,
    NlTagSearchService,
    TagVocabEntry,
    TagVocabIndex,
    TagVocabSnapshot,
    build_boolean_query,
    load_structured_tag_categories,
    parse_and_validate_tag_groups,
    quote_tag_token,
    resolve_nl_search_config,
)


def _seed_work(
    db: MediaDatabase,
    *,
    source: str,
    creator_handle: str,
    work_id: str,
    title: str,
    native_tags: list[str] | None = None,
    ai_tags: list[tuple[str, float, str]] | None = None,
    trashed: bool = False,
) -> int:
    now = int(time.time())
    with db._write_lock:
        conn = db._get_conn()
        c_row = conn.execute(
            "SELECT id FROM creators WHERE source = ? AND handle = ?",
            (source, creator_handle),
        ).fetchone()
        if c_row is not None:
            cid = int(c_row["id"])
        else:
            cid = int(
                conn.execute(
                    """
                    INSERT INTO creators (source, handle, display_name, folder_rel_path, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (source, creator_handle, creator_handle, creator_handle, now),
                ).lastrowid
            )
        tag_objs = [{"name": t, "translated_name": "", "namespace": ""} for t in (native_tags or [])]
        row_id = int(
            conn.execute(
                """
                INSERT INTO works (
                    source, creator_id, work_id, author_handle, title, content_text,
                    published_at, crawled_at, media_count, cover_rel_path,
                    has_video, is_favorite, tags_json, trashed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 0, 0, ?, ?)
                """,
                (
                    source,
                    cid,
                    work_id,
                    creator_handle,
                    title,
                    title,
                    now,
                    now,
                    f"{creator_handle}/{work_id}_0.jpg",
                    json.dumps(tag_objs, ensure_ascii=False),
                    now if trashed else 0,
                ),
            ).lastrowid
        )
        conn.execute(
            """
            INSERT INTO media_files (work_id, media_index, rel_path, media_type, width, height, file_size)
            VALUES (?, 0, ?, 'image', 1000, 1200, 1024)
            """,
            (row_id, f"{creator_handle}/{work_id}_0.jpg"),
        )
        for t in native_tags or []:
            conn.execute(
                "INSERT OR IGNORE INTO tags (name, translated_name, namespace) VALUES (?, '', '')",
                (t,),
            )
            tid = int(
                conn.execute("SELECT id FROM tags WHERE namespace = '' AND name = ?", (t,)).fetchone()[0]
            )
            conn.execute("INSERT OR IGNORE INTO work_tags (work_id, tag_id) VALUES (?, ?)", (row_id, tid))
        if ai_tags:
            conn.executemany(
                """
                INSERT OR REPLACE INTO ai_work_tags
                    (work_id, tag_name, translated_name, namespace, tag_source, score, hit_pages, updated_at)
                VALUES (?, ?, '', ?, 'wd14', ?, 1, ?)
                """,
                [(row_id, name, ns, score, now) for name, score, ns in ai_tags],
            )
        conn.commit()
    return row_id


class TestNlTagSearch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_structured_json_excludes_category_keys_and_ranks_by_count_desc(self) -> None:
        vocab_path = os.path.join(self.root, "tag_categories.json")
        with open(vocab_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "body_detail": ["a_whip_rare", "whip", "holding_whip", "zero_count_tag"],
                    "character": ["artoria_pendragon_(fate)", "unused_character"],
                },
                fh,
                ensure_ascii=False,
            )

        parsed = load_structured_tag_categories(vocab_path)
        self.assertNotIn("body_detail", parsed)
        self.assertNotIn("character", parsed)
        self.assertIn("holding_whip", parsed)

        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "a.db"))
        hub.register_db("beta", os.path.join(self.root, "b.db"))
        try:
            db_a = hub.get_db("alpha")
            db_b = hub.get_db("beta")
            # holding_whip: 4 works across two DBs
            for i in range(3):
                _seed_work(db_a, source="alpha", creator_handle="u1", work_id=f"w{i}", title=f"t{i}", native_tags=["holding_whip"])
            _seed_work(
                db_b,
                source="beta",
                creator_handle="u2",
                work_id="wb1",
                title="tb1",
                ai_tags=[("holding_whip", 0.88, "general"), ("whip", 0.72, "general")],
            )
            # whip: 2 works total (1 above + 1 below); a_whip_rare: 1 work (alphabetically first!)
            _seed_work(
                db_a,
                source="alpha",
                creator_handle="u1",
                work_id="w_rare",
                title="rare",
                native_tags=["a_whip_rare", "whip"],
            )
            # trashed work & sub-threshold AI tag must NOT be counted
            _seed_work(
                db_a,
                source="alpha",
                creator_handle="u1",
                work_id="w_trash",
                title="trash",
                native_tags=["zero_count_tag"],
                trashed=True,
            )
            _seed_work(
                db_b,
                source="beta",
                creator_handle="u2",
                work_id="w_low_score",
                title="low",
                ai_tags=[("zero_count_tag", 0.12, "general")],
            )

            idx = TagVocabIndex(hub, vocab_json_path=vocab_path)
            snap = idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85})

            # 严禁分类名或 0 频次词混入
            self.assertIsNone(snap.lookup_exact("body_detail"))
            self.assertIsNone(snap.lookup_exact("character"))
            self.assertIsNone(snap.lookup_exact("zero_count_tag"))
            self.assertIsNone(snap.lookup_exact("unused_character"))

            # limit=2 时必须按 count 降序截断（holding_whip=4, whip=2），绝不能被字母靠前的 a_whip_rare=1 挤掉
            top2 = snap.search_tags(["WHIP"], limit=2)
            self.assertEqual([x["tag"] for x in top2], ["holding_whip", "whip"])
            self.assertEqual([x["count"] for x in top2], [4, 2])
            self.assertEqual(top2[0].get("category"), "body_detail")

            # 缓存复用与写入后自动失效
            snap_cached = idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85})
            self.assertIs(snap_cached, snap)

            _seed_work(
                db_a,
                source="alpha",
                creator_handle="u1",
                work_id="w_new",
                title="new",
                native_tags=["artoria_pendragon_(fate)"],
            )
            snap_refreshed = idx.get_snapshot(
                ai_thresholds={"general": 0.45, "character": 0.85},
                force_refresh=True,
            )
            self.assertIsNot(snap_refreshed, snap)
            self.assertIsNotNone(snap_refreshed.lookup_exact("artoria_pendragon_(fate)"))
        finally:
            hub.close_all()

    def test_boolean_query_quoting_and_sqlite_or_and_execution(self) -> None:
        self.assertEqual(quote_tag_token("black_pantyhose"), "#black_pantyhose")
        self.assertEqual(quote_tag_token("artoria_pendragon_(fate)"), '#"artoria_pendragon_(fate)"')
        self.assertEqual(quote_tag_token("black pantyhose"), '#"black pantyhose"')

        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "bool_a.db"))
        hub.register_db("beta", os.path.join(self.root, "bool_b.db"))
        try:
            db_a = hub.get_db("alpha")
            db_b = hub.get_db("beta")
            # w1: beach + sunset + black_pantyhose (matches all 3 groups)
            _seed_work(
                db_a,
                source="alpha",
                creator_handle="c1",
                work_id="101",
                title="hit1",
                native_tags=["beach", "sunset"],
                ai_tags=[("black_pantyhose", 0.91, "general")],
            )
            # w2: ocean + dusk + black_pantyhose + artoria_pendragon_(fate) (matches all groups via OR)
            _seed_work(
                db_b,
                source="beta",
                creator_handle="c2",
                work_id="201",
                title="hit2",
                native_tags=["artoria_pendragon_(fate)"],
                ai_tags=[("ocean", 0.82, "general"), ("dusk", 0.77, "general"), ("black_pantyhose", 0.85, "general")],
            )
            # w3: beach + black_pantyhose (missing sunset/dusk -> should NOT match 3-group query, SHOULD match after removing sunset group)
            _seed_work(
                db_a,
                source="alpha",
                creator_handle="c1",
                work_id="102",
                title="partial",
                native_tags=["beach"],
                ai_tags=[("black_pantyhose", 0.88, "general")],
            )

            q3 = build_boolean_query([["beach", "ocean"], ["sunset", "dusk"], ["black_pantyhose"]])
            parsed = parse_search_query(q3)
            self.assertFalse(parsed.get("errors"))
            self.assertIsNotNone(parsed.get("ast"))

            res3 = hub.query_works_stream(query=q3, ai_thresholds={"general": 0.45, "character": 0.85})
            hit_ids_3 = sorted((it["source"], it["work_id"]) for it in res3["items"])
            self.assertEqual(hit_ids_3, [("alpha", "101"), ("beta", "201")])

            # 模拟前端剔除 ["sunset", "dusk"] 条件组后直接重查 SQLite（无需再调 LLM）
            q2 = build_boolean_query([["beach", "ocean"], ["black_pantyhose"]])
            res2 = hub.query_works_stream(query=q2, ai_thresholds={"general": 0.45, "character": 0.85})
            hit_ids_2 = sorted((it["source"], it["work_id"]) for it in res2["items"])
            self.assertEqual(hit_ids_2, [("alpha", "101"), ("alpha", "102"), ("beta", "201")])

            # 含括号特殊标签必须正确转义并精确命中
            q_char = build_boolean_query([["artoria_pendragon_(fate)"], ["ocean", "shore"]])
            res_char = hub.query_works_stream(query=q_char, ai_thresholds={"general": 0.45, "character": 0.85})
            self.assertEqual([(it["source"], it["work_id"]) for it in res_char["items"]], [("beta", "201")])
        finally:
            hub.close_all()

    def test_whitelist_strict_validation(self) -> None:
        snap = TagVocabSnapshot(
            [
                TagVocabEntry("beach", "beach", 500, "海滩", "海滩"),
                TagVocabEntry("ocean", "ocean", 300, "海洋", "海洋"),
                TagVocabEntry("black_pantyhose", "black_pantyhose", 420, "黑丝", "黑丝"),
            ]
        )
        res = parse_and_validate_tag_groups(
            ["ocean or beach or fake_coast", "hallucinated_only", "#black_pantyhose"],
            snap,
        )
        self.assertEqual(len(res.groups), 2)
        self.assertEqual(res.groups[0].tags, ("beach", "ocean"))
        self.assertEqual(res.groups[1].tags, ("black_pantyhose",))
        self.assertEqual(res.dropped_tags, ("fake_coast", "hallucinated_only"))
        self.assertEqual(res.boolean_query, "(#beach OR #ocean) #black_pantyhose")

    def test_app_config_nl_search_inheritance_masking_and_key_isolation(self) -> None:
        cfg_path = os.path.join(self.root, "app_settings.json")
        save_app_settings(
            {
                "plugins_global": {
                    "llm": {
                        "api_base": "https://api.deepseek.com/v1",
                        "api_key": "sk-global-secret-123456",
                        "model": "deepseek-chat",
                        "timeout_sec": 60,
                        "reasoning_effort": "low",
                    },
                    "nl_search": {
                        "api_base": "",
                        "api_key": "",
                        "model": "",
                        "timeout_sec": None,
                        "reasoning_effort": "",
                    },
                }
            },
            path=cfg_path,
        )
        loaded = load_app_settings(cfg_path)
        # 1. 默认留空：完整继承 plugins_global.llm
        cfg_inherit, extra = resolve_nl_search_config(settings=loaded)
        self.assertEqual(cfg_inherit.api_base, "https://api.deepseek.com/v1")
        self.assertEqual(cfg_inherit.api_key, "sk-global-secret-123456")
        self.assertEqual(cfg_inherit.model, "deepseek-chat")
        self.assertEqual(cfg_inherit.timeout_sec, 60.0)
        self.assertEqual(extra, {})

        # 2. 单独指向本机 Ollama 且留空 api_key：绝不泄露全局 DeepSeek 密钥，支持 extra_body 与关闭思考
        updated = update_app_settings(
            {
                "plugins_global": {
                    "nl_search": {
                        "api_base": "http://127.0.0.1:11434/v1",
                        "api_key": "",
                        "model": "qwen3:8b",
                        "timeout_sec": 25,
                        "reasoning_effort": "off",
                        "extra_body": '{"enable_thinking": false}',
                    }
                }
            },
            path=cfg_path,
        )
        cfg_local, extra_local = resolve_nl_search_config(settings=updated)
        self.assertEqual(cfg_local.api_base, "http://127.0.0.1:11434/v1")
        self.assertEqual(cfg_local.api_key, "")
        self.assertTrue(cfg_local.is_loopback)
        self.assertEqual(cfg_local.model, "qwen3:8b")
        self.assertEqual(cfg_local.timeout_sec, 25.0)
        self.assertEqual(cfg_local.reasoning_effort, "off")
        self.assertEqual(extra_local, {"enable_thinking": False})

        # 3. 单独填写搜索模型密钥 -> 脱敏下发 -> 回传占位符还原真值
        updated2 = update_app_settings(
            {"plugins_global": {"nl_search": {"api_key": "sk-nl-only-987654"}}},
            path=cfg_path,
        )
        masked = mask_plugins_global_for_display(updated2["plugins_global"])
        self.assertEqual(masked["llm"]["api_key"], SECRET_MASK_SENTINEL)
        self.assertEqual(masked["nl_search"]["api_key"], SECRET_MASK_SENTINEL)

        after_roundtrip = update_app_settings(
            {"plugins_global": {"nl_search": {"api_key": SECRET_MASK_SENTINEL, "model": "qwen3:14b"}}},
            path=cfg_path,
        )
        self.assertEqual(after_roundtrip["plugins_global"]["nl_search"]["api_key"], "sk-nl-only-987654")
        self.assertEqual(after_roundtrip["plugins_global"]["nl_search"]["model"], "qwen3:14b")

        # 4. 非法 extra_body 拒绝静默忽略
        bad_settings = dict(updated)
        bad_settings["plugins_global"] = dict(updated["plugins_global"])
        bad_settings["plugins_global"]["nl_search"] = dict(updated["plugins_global"]["nl_search"], extra_body="[1,2,3]")
        with self.assertRaises(LlmConfigError):
            resolve_nl_search_config(settings=bad_settings)

    def test_agent_multi_round_tool_calling_and_extra_body_wire(self) -> None:
        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "agent.db"))
        try:
            db = hub.get_db("alpha")
            _seed_work(
                db,
                source="alpha",
                creator_handle="u1",
                work_id="1",
                title="scene",
                ai_tags=[
                    ("beach", 0.9, "general"),
                    ("ocean", 0.85, "general"),
                    ("sunset", 0.88, "general"),
                    ("black_pantyhose", 0.92, "general"),
                ],
            )

            recorded_requests: list[dict] = []

            def handler(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content.decode("utf-8"))
                recorded_requests.append(body)
                turn = len(recorded_requests)
                if turn == 1:
                    return httpx.Response(
                        200,
                        json={
                            "model": "qwen3:8b",
                            "choices": [
                                {
                                    "finish_reason": "tool_calls",
                                    "message": {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [
                                            {
                                                "id": "call_1",
                                                "type": "function",
                                                "function": {
                                                    "name": "search_tags",
                                                    "arguments": json.dumps({"keywords": ["beach", "ocean"], "limit": 20}),
                                                },
                                            },
                                            {
                                                "id": "call_2",
                                                "type": "function",
                                                "function": {
                                                    "name": "search_tags",
                                                    "arguments": json.dumps({"keywords": ["pantyhose", "sunset"]}),
                                                },
                                            },
                                        ],
                                    },
                                }
                            ],
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "model": "qwen3:8b",
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {
                                    "role": "assistant",
                                    "content": '<think>分析完成</think>["beach or ocean or fake_sea", "sunset", "black_pantyhose"]',
                                },
                            }
                        ],
                    },
                )

            transport = httpx.MockTransport(handler)
            settings = {
                "plugins_global": {
                    "llm": {
                        "api_base": "http://127.0.0.1:11434/v1",
                        "api_key": "",
                        "model": "qwen3:8b",
                        "timeout_sec": 30,
                        "reasoning_effort": "off",
                    },
                    "nl_search": {
                        "extra_body": '{"enable_thinking": false}',
                    },
                },
                "ai_tagging": {"tag_thresholds": {"general": 0.45, "character": 0.85}},
            }

            svc = NlTagSearchService(
                hub,
                settings_provider=lambda: settings,
                client_factory=lambda cfg: AsyncLlmClient(cfg, transport=transport),
            )
            res = asyncio.run(svc.translate_query("海边日落穿黑丝"))

            self.assertEqual(len(recorded_requests), 2)
            # 验证第一轮携带了 tools、关闭深度思考参数与 extra_body 透传
            self.assertIn("tools", recorded_requests[0])
            self.assertEqual(recorded_requests[0].get("thinking"), {"type": "disabled"})
            self.assertEqual(recorded_requests[0].get("enable_thinking"), False)
            # 验证第二轮已将两条 tool 结果回填至 messages
            tool_msgs = [m for m in recorded_requests[1]["messages"] if m.get("role") == "tool"]
            self.assertEqual(len(tool_msgs), 2)
            # 验证幻觉词 fake_sea 被白名单剔除
            self.assertEqual(res.rounds, 1)
            self.assertEqual(res.tool_calls_count, 2)
            self.assertEqual(res.dropped_tags, ("fake_sea",))
            self.assertEqual(res.boolean_query, "(#beach OR #ocean) #sunset #black_pantyhose")
        finally:
            hub.close_all()

    def test_fault_injection_max_rounds_hallucination_and_unreachable(self) -> None:
        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "fault.db"))
        try:
            db = hub.get_db("alpha")
            _seed_work(db, source="alpha", creator_handle="u1", work_id="1", title="x", native_tags=["beach"])

            base_settings = {
                "plugins_global": {
                    "llm": {
                        "api_base": "http://127.0.0.1:11434/v1",
                        "api_key": "",
                        "model": "local-small",
                        "timeout_sec": 15,
                        "reasoning_effort": "off",
                    },
                    "nl_search": {},
                }
            }

            # 故障 1：连续 3 轮都要求调用工具 -> 第 4 次必须剥离 tools 强制收口；且全幻觉词严格报错不降级
            calls = []

            def loop_handler(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content.decode("utf-8"))
                calls.append(body)
                if len(calls) <= 3:
                    return httpx.Response(
                        200,
                        json={
                            "choices": [
                                {
                                    "finish_reason": "tool_calls",
                                    "message": {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [
                                            {
                                                "id": f"c_{len(calls)}",
                                                "type": "function",
                                                "function": {"name": "search_tags", "arguments": '{"keywords": ["nope"]}'},
                                            }
                                        ],
                                    },
                                }
                            ]
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": '["totally_fake_tag"]'},
                            }
                        ]
                    },
                )

            svc1 = NlTagSearchService(
                hub,
                settings_provider=lambda: base_settings,
                client_factory=lambda cfg: AsyncLlmClient(cfg, transport=httpx.MockTransport(loop_handler)),
            )
            with self.assertRaises(NlTagSearchError) as ctx1:
                asyncio.run(svc1.translate_query("完全不存在的场景"))
            self.assertEqual(ctx1.exception.error_code, "no_tags_matched")
            self.assertEqual(len(calls), 4)
            self.assertNotIn("tools", calls[3])

            # 故障 2：本地服务未启动 (ConnectError) -> 明确返回 llm_unreachable，不降级普通搜索
            def down_handler(request: httpx.Request) -> httpx.Response:
                raise httpx.ConnectError("Connection refused", request=request)

            svc2 = NlTagSearchService(
                hub,
                settings_provider=lambda: base_settings,
                client_factory=lambda cfg: AsyncLlmClient(
                    LlmConfig(
                        api_base=cfg.api_base,
                        api_key=cfg.api_key,
                        model=cfg.model,
                        max_retries=0,
                    ),
                    transport=httpx.MockTransport(down_handler),
                ),
            )
            with self.assertRaises(NlTagSearchError) as ctx2:
                asyncio.run(svc2.translate_query("海边"))
            self.assertEqual(ctx2.exception.error_code, "llm_unreachable")

            # 故障 3：模型未配置（远程缺 api_key）-> 返回 llm_unconfigured
            unconfigured = {
                "plugins_global": {
                    "llm": {
                        "api_base": "https://api.openai.com/v1",
                        "api_key": "",
                        "model": "gpt-4o-mini",
                    }
                }
            }
            svc3 = NlTagSearchService(hub, settings_provider=lambda: unconfigured)
            with self.assertRaises(NlTagSearchError) as ctx3:
                asyncio.run(svc3.translate_query("海边"))
            self.assertEqual(ctx3.exception.error_code, "llm_unconfigured")

            # 故障 4：响应持续非 JSON 数组 -> 重试一次后严格报错 response_format，不拆解自由文本
            bad_calls = 0

            def bad_json_handler(request: httpx.Request) -> httpx.Response:
                nonlocal bad_calls
                bad_calls += 1
                if bad_calls == 1:
                    return httpx.Response(
                        200,
                        json={
                            "choices": [
                                {
                                    "finish_reason": "tool_calls",
                                    "message": {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [
                                            {
                                                "id": "c1",
                                                "type": "function",
                                                "function": {"name": "search_tags", "arguments": '{"keywords": ["beach"]}'},
                                            }
                                        ],
                                    },
                                }
                            ]
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": "我觉得可以用 beach 标签来搜"},
                            }
                        ]
                    },
                )

            svc4 = NlTagSearchService(
                hub,
                settings_provider=lambda: base_settings,
                client_factory=lambda cfg: AsyncLlmClient(cfg, transport=httpx.MockTransport(bad_json_handler)),
            )
            with self.assertRaises(NlTagSearchError) as ctx4:
                asyncio.run(svc4.translate_query("海边"))
            self.assertEqual(ctx4.exception.error_code, "response_format")
            self.assertEqual(bad_calls, 3)  # 1 轮工具 + 1 次坏输出 + 1 次格式纠错重试
        finally:
            hub.close_all()

    def test_vocab_trashed_subtraction_and_single_stat_batch_translation(self) -> None:
        """回归测试：回收站增量扣减精确排除已删作品，且批量查译名仅做一次文件 stat。"""
        from unittest import mock
        from core.tag_dict import TagTranslationDictionary

        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "trash_sub.db"))
        try:
            db = hub.get_db("alpha")
            w_active = _seed_work(
                db,
                source="alpha",
                creator_handle="artist1",
                work_id="a1",
                title="active work",
                native_tags=["shared_tag", "active_only"],
                ai_tags=[("Shared_AI", 0.90, "general"), ("Active_AI", 0.88, "general")],
            )
            w_trashed = _seed_work(
                db,
                source="alpha",
                creator_handle="artist1",
                work_id="a2",
                title="trashed work",
                native_tags=["shared_tag", "trashed_only"],
                ai_tags=[("shared_ai", 0.95, "general"), ("trashed_ai", 0.92, "general")],
                trashed=True,
            )
            self.assertNotEqual(w_active, w_trashed)

            # 构造独立本地词典并统计 os.stat 次数，验证 200+ 标签批量查译名仅触发 1 次 stat
            dict_path = os.path.join(self.root, "tag_translations_batch.json")
            tdict = TagTranslationDictionary(dict_path)
            tdict.merge_tag_pairs(
                [{"name": f"tag_{i}", "translated_name": f"标签{i}"} for i in range(200)]
            )
            real_stat = os.stat
            stat_calls = 0

            def _counting_stat(path, *args, **kwargs):
                nonlocal stat_calls
                if os.path.abspath(str(path)) == os.path.abspath(dict_path):
                    stat_calls += 1
                return real_stat(path, *args, **kwargs)

            with mock.patch("core.tag_dict.os.stat", side_effect=_counting_stat):
                batch = tdict.format_translated_names_batch([f"tag_{i}" for i in range(200)])
            self.assertEqual(len(batch), 200)
            self.assertEqual(batch["tag_0"], "标签0")
            self.assertLessEqual(stat_calls, 1)

            # 校验回收站增量扣减结果（原站 + AI 标签各自精确扣除已入回收站作品）
            idx = TagVocabIndex(hub, vocab_json_path="")
            snap = idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85})
            self.assertEqual(snap.lookup_exact("shared_tag").count, 1)  # type: ignore[union-attr]
            self.assertEqual(snap.lookup_exact("active_only").count, 1)  # type: ignore[union-attr]
            self.assertIsNone(snap.lookup_exact("trashed_only"))
            self.assertEqual(snap.lookup_exact("shared_ai").count, 1)  # type: ignore[union-attr]
            self.assertEqual(snap.lookup_exact("active_ai").count, 1)  # type: ignore[union-attr]
            self.assertIsNone(snap.lookup_exact("trashed_ai"))
        finally:
            hub.close_all()

    def test_elapsed_ms_measures_only_llm_calls(self) -> None:
        """elapsed_ms 必须仅统计 chat_completion 耗时，排除词库快照加载与本地工具检索耗时。"""
        from unittest import mock

        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "elapsed.db"))
        try:
            db = hub.get_db("alpha")
            _seed_work(db, source="alpha", creator_handle="u1", work_id="1", title="x", native_tags=["beach"])

            clock = {"t": 10.0}
            turn = {"n": 0}

            def _fake_handler(request: httpx.Request) -> httpx.Response:
                turn["n"] += 1
                if turn["n"] == 1:
                    clock["t"] += 0.125  # 125ms LLM round 1
                    return httpx.Response(
                        200,
                        json={
                            "model": "qwen3:8b",
                            "choices": [
                                {
                                    "finish_reason": "tool_calls",
                                    "message": {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [
                                            {
                                                "id": "call_1",
                                                "type": "function",
                                                "function": {"name": "search_tags", "arguments": '{"keywords": ["beach"]}'},
                                            }
                                        ],
                                    },
                                }
                            ],
                        },
                    )
                clock["t"] += 0.075  # 75ms LLM round 2
                return httpx.Response(
                    200,
                    json={
                        "model": "qwen3:8b",
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": '["beach"]'},
                            }
                        ],
                    },
                )

            settings = {
                "plugins_global": {
                    "llm": {
                        "api_base": "http://127.0.0.1:11434/v1",
                        "api_key": "",
                        "model": "qwen3:8b",
                        "timeout_sec": 30,
                        "reasoning_effort": "off",
                    },
                    "nl_search": {},
                }
            }
            svc = NlTagSearchService(
                hub,
                settings_provider=lambda: settings,
                vocab_json_path="",
                client_factory=lambda cfg: AsyncLlmClient(cfg, transport=httpx.MockTransport(_fake_handler)),
            )
            real_get_snapshot = svc.vocab_index.get_snapshot_with_budget

            def _slow_get_snapshot(*args, **kwargs):
                snap = real_get_snapshot(*args, **kwargs)
                clock["t"] += 2.5  # 模拟冷启动加载词库 2500ms
                real_search = snap.search_tags

                def _slow_search(*s_args, **s_kwargs):
                    clock["t"] += 0.5  # 模拟本地工具查词 500ms
                    return real_search(*s_args, **s_kwargs)

                snap.search_tags = _slow_search  # type: ignore[method-assign]
                return snap

            with mock.patch.object(svc.vocab_index, "get_snapshot_with_budget", side_effect=_slow_get_snapshot):
                with mock.patch("core.nl_search.agent.time.perf_counter", side_effect=lambda: clock["t"]):
                    res = asyncio.run(svc.translate_query("海边"))

            self.assertEqual(res.elapsed_ms, 200)
            self.assertEqual(res.vocab_ms, 2500)
            self.assertEqual(res.total_ms, 3200)
            payload = res.to_dict()
            self.assertEqual(payload["vocab_ms"], 2500)
            self.assertEqual(payload["total_ms"], 3200)
        finally:
            hub.close_all()

    def test_swr_returns_stale_immediately_and_refreshes_after_cooldown(self) -> None:
        """热快照命中 SWR：写锁/epoch 变更不阻塞立即返回旧快照，冷却期内不刷库，冷却期满后台单线程刷新。"""
        import threading
        from unittest import mock

        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "swr.db"))
        try:
            db = hub.get_db("alpha")
            _seed_work(db, source="alpha", creator_handle="u1", work_id="1", title="t1", native_tags=["beach"])

            idx = TagVocabIndex(hub, vocab_json_path="", soft_refresh_interval_sec=0.12)
            query_calls = {"n": 0}
            refresh_done = threading.Event()
            from core.nl_search import vocab as vocab_mod

            real_query = vocab_mod._query_single_db_tag_counts

            def _counting_query(*args, **kwargs):
                query_calls["n"] += 1
                res = real_query(*args, **kwargs)
                if query_calls["n"] >= 2:
                    refresh_done.set()
                return res

            with mock.patch("core.nl_search.vocab._query_single_db_tag_counts", side_effect=_counting_query):
                snap1 = idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85})
                self.assertEqual(query_calls["n"], 1)
                self.assertIsNotNone(snap1.lookup_exact("beach"))

                # 模拟写入新标签 + 外部持有 db._write_lock + epoch 变更：SWR 必须 0ms 立即返回旧快照且冷却期内不启动重扫
                _seed_work(db, source="alpha", creator_handle="u1", work_id="2", title="t2", native_tags=["sunset"])
                db._summary_cache_epoch = int(getattr(db, "_summary_cache_epoch", 0)) + 1
                with db._write_lock:
                    t0 = time.perf_counter()
                    snap_stale = idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85})
                    dt = time.perf_counter() - t0
                self.assertIs(snap_stale, snap1)
                self.assertLess(dt, 0.05)
                self.assertEqual(query_calls["n"], 1)  # 冷却期内不触发后台重扫

                # 等待软冷却期满后再次请求：本次仍立即返回旧快照，同时触发 1 个后台线程静默重建
                time.sleep(0.16)
                snap_trigger = idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85})
                self.assertIs(snap_trigger, snap1)
                self.assertTrue(refresh_done.wait(timeout=3.0))
                # 等待后台线程原子替换快照
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    snap_new = idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85})
                    if snap_new is not snap1:
                        break
                    time.sleep(0.01)
                self.assertIsNot(snap_new, snap1)
                self.assertIsNotNone(snap_new.lookup_exact("sunset"))
                self.assertEqual(query_calls["n"], 2)
        finally:
            hub.close_all()

    def test_concurrent_cold_start_singleflight_scans_once(self) -> None:
        """并发冷启动触发 singleflight：多个请求同时冷建仅执行一次扫库，共享同一快照。"""
        import threading
        from unittest import mock

        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "singleflight.db"))
        try:
            db = hub.get_db("alpha")
            _seed_work(db, source="alpha", creator_handle="u1", work_id="1", title="t1", native_tags=["ocean"])
            idx = TagVocabIndex(hub, vocab_json_path="", soft_refresh_interval_sec=30.0)

            call_lock = threading.Lock()
            query_calls = {"n": 0}
            from core.nl_search import vocab as vocab_mod

            real_query = vocab_mod._query_single_db_tag_counts

            def _slow_query(*args, **kwargs):
                with call_lock:
                    query_calls["n"] += 1
                time.sleep(0.08)
                return real_query(*args, **kwargs)

            results: list[TagVocabSnapshot] = []
            errors: list[BaseException] = []
            barrier = threading.Barrier(6)

            def _worker() -> None:
                try:
                    barrier.wait()
                    results.append(idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85}))
                except BaseException as exc:
                    errors.append(exc)

            with mock.patch("core.nl_search.vocab._query_single_db_tag_counts", side_effect=_slow_query):
                threads = [threading.Thread(target=_worker) for _ in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=5.0)

            self.assertEqual(errors, [])
            self.assertEqual(len(results), 6)
            self.assertEqual(query_calls["n"], 1)
            for snap in results[1:]:
                self.assertIs(snap, results[0])
        finally:
            hub.close_all()

    def test_swr_bg_refresh_failure_preserves_old_snapshot_and_recovers(self) -> None:
        """故障注入：后台 SWR 刷新抛异常时旧快照不丢、释放 refreshing 标志，且冷却后可恢复。"""
        import threading
        from unittest import mock

        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "swr_fail.db"))
        try:
            db = hub.get_db("alpha")
            _seed_work(db, source="alpha", creator_handle="u1", work_id="1", title="t1", native_tags=["beach"])
            idx = TagVocabIndex(hub, vocab_json_path="", soft_refresh_interval_sec=0.08)

            snap1 = idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85})
            _seed_work(db, source="alpha", creator_handle="u1", work_id="2", title="t2", native_tags=["kimono"])
            db._summary_cache_epoch = int(getattr(db, "_summary_cache_epoch", 0)) + 1

            failed_ev = threading.Event()
            recovered_ev = threading.Event()
            phase = {"mode": "fail"}
            from core.nl_search import vocab as vocab_mod

            real_query = vocab_mod._query_single_db_tag_counts

            def _flaky_query(*args, **kwargs):
                if phase["mode"] == "fail":
                    failed_ev.set()
                    raise RuntimeError("simulated db transient failure")
                res = real_query(*args, **kwargs)
                recovered_ev.set()
                return res

            with mock.patch("core.nl_search.vocab._query_single_db_tag_counts", side_effect=_flaky_query):
                time.sleep(0.11)
                self.assertIs(idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85}), snap1)
                self.assertTrue(failed_ev.wait(timeout=3.0))
                # 等待后台线程完成异常收尾并释放 refreshing 标志
                time.sleep(0.05)
                self.assertEqual(len(idx._refreshing_scopes), 0)
                self.assertIs(idx._snapshots.get(""), snap1)

                # 恢复正常后，冷却期满再次触发 SWR 必须成功更新快照
                phase["mode"] = "ok"
                time.sleep(0.11)
                self.assertIs(idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85}), snap1)
                self.assertTrue(recovered_ev.wait(timeout=3.0))
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    cur = idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85})
                    if cur is not snap1:
                        break
                    time.sleep(0.01)
                self.assertIsNot(cur, snap1)
                self.assertIsNotNone(cur.lookup_exact("kimono"))
        finally:
            hub.close_all()

    def test_bigram_search_matches_linear_scan_on_large_vocab(self) -> None:
        """大词库（>=256 条）2-gram 倒排索引检索结果必须与线性扫描完全一致，零漏召回。"""
        entries = [
            TagVocabEntry(f"tag_{i:04d}", f"tag_{i:04d}", 1000 - i, f"标签{i}", f"标签{i}")
            for i in range(400)
        ]
        entries.extend(
            [
                TagVocabEntry("black_pantyhose", "black_pantyhose", 950, "黑丝", "黑丝"),
                TagVocabEntry("white_pantyhose", "white_pantyhose", 820, "白丝", "白丝"),
                TagVocabEntry("dragon_horns", "dragon_horns", 50, "龙角", "龙角"),
                TagVocabEntry("eastern_dragon", "eastern_dragon", 120, "东方龙", "东方龙"),
                TagVocabEntry("space separated_tag", "space separated_tag", 300, "空格标签", "空格标签"),
            ]
        )
        snap = TagVocabSnapshot(entries)

        def _linear_ref(keywords: list[str], limit: int) -> list[str]:
            terms = []
            for k in keywords:
                kl = k.strip().lower()
                if not kl:
                    continue
                alt = kl.replace(" ", "_") if " " in kl else (kl.replace("_", " ") if "_" in kl else kl)
                terms.append((kl, alt))
            out = []
            for e in snap.entries:
                if any(kw in e.name_lower or (alt != kw and alt in e.name_lower) or (e.translated_lower and kw in e.translated_lower) for kw, alt in terms):
                    out.append(e.name)
                    if len(out) >= limit:
                        break
            return out

        for kws, lim in [
            (["pantyhose"], 10),
            (["dragon"], 5),
            (["黑丝"], 5),
            (["space_separated"], 5),
            (["nonexistent_xyz"], 5),
            (["a"], 10),  # 单字符回退线性扫描
        ]:
            got = [item["tag"] for item in snap.search_tags(kws, limit=lim)]
            self.assertEqual(got, _linear_ref(kws, lim), f"mismatch for kws={kws}")

    def test_client_pool_reuse_and_rebuild_on_config_change(self) -> None:
        """同连接池配置复用 AsyncLlmClient（切换 model 亦复用）；换端点/密钥/超时重建并关闭旧实例。"""
        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "pool.db"))
        try:
            db = hub.get_db("alpha")
            _seed_work(db, source="alpha", creator_handle="u1", work_id="1", title="x", native_tags=["beach"])

            created: list[tuple[LlmConfig, object]] = []
            closed_ids: list[int] = []

            class _TrackingClient(AsyncLlmClient):
                async def aclose(self) -> None:
                    closed_ids.append(id(self))
                    await super().aclose()

            def _handler(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content.decode("utf-8"))
                has_tools = "tools" in body
                if has_tools:
                    return httpx.Response(
                        200,
                        json={
                            "model": body.get("model"),
                            "choices": [
                                {
                                    "finish_reason": "tool_calls",
                                    "message": {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [
                                            {
                                                "id": "call_1",
                                                "type": "function",
                                                "function": {"name": "search_tags", "arguments": '{"keywords": ["beach"]}'},
                                            }
                                        ],
                                    },
                                }
                            ],
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "model": body.get("model"),
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": '["beach"]'},
                            }
                        ],
                    },
                )

            transport = httpx.MockTransport(_handler)
            settings_ref = {
                "cfg": {
                    "plugins_global": {
                        "llm": {
                            "api_base": "http://127.0.0.1:11434/v1",
                            "api_key": "",
                            "model": "qwen3:8b",
                            "timeout_sec": 30,
                            "reasoning_effort": "off",
                        },
                        "nl_search": {},
                    }
                }
            }

            def _factory(cfg: LlmConfig) -> AsyncLlmClient:
                c = _TrackingClient(cfg, transport=transport)
                created.append((cfg, c))
                return c

            svc = NlTagSearchService(
                hub,
                settings_provider=lambda: settings_ref["cfg"],
                vocab_json_path="",
                client_factory=_factory,
            )

            async def _run() -> None:
                r1 = await svc.translate_query("海边")
                r2 = await svc.translate_query("海边", config_override={"model": "qwen3:14b"})
                self.assertEqual(len(created), 1)
                self.assertEqual(closed_ids, [])
                self.assertEqual(r2.model, "qwen3:14b")
                self.assertIn("vocab_ms", r1.to_dict())
                self.assertIn("total_ms", r1.to_dict())
                self.assertGreaterEqual(r1.total_ms, r1.vocab_ms)

                # 修改 timeout_sec -> 触发重建并关闭旧客户端
                settings_ref["cfg"] = {
                    "plugins_global": {
                        "llm": {
                            "api_base": "http://127.0.0.1:11434/v1",
                            "api_key": "",
                            "model": "qwen3:14b",
                            "timeout_sec": 45,
                            "reasoning_effort": "off",
                        },
                        "nl_search": {},
                    }
                }
                await svc.translate_query("海边")
                self.assertEqual(len(created), 2)
                self.assertEqual(closed_ids, [id(created[0][1])])

                await svc.aclose()
                self.assertEqual(closed_ids, [id(created[0][1]), id(created[1][1])])

            asyncio.run(_run())
        finally:
            hub.close_all()

    def test_ai_vocab_query_uses_covering_index_without_temp_btree(self) -> None:
        """EXPLAIN QUERY PLAN：真实捕获 _query_single_db_tag_counts 的 AI 聚合 SQL，必须命中覆盖索引且无 TEMP B-TREE。"""
        from unittest import mock
        from core.nl_search.vocab import _query_single_db_tag_counts

        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "cover_plan.db"))
        try:
            db = hub.get_db("alpha")
            for i in range(5):
                _seed_work(
                    db,
                    source="alpha",
                    creator_handle="u1",
                    work_id=f"w{i}",
                    title=f"t{i}",
                    ai_tags=[("blue_hair", 0.9, "general"), ("long_hair", 0.85, "general")],
                )
            conn = db._get_conn()
            conn.execute("ANALYZE")

            captured: list[tuple[str, tuple]] = []

            class _SpyConn:
                def execute(self, sql: str, params=()):
                    if "GROUP BY awt.tag_name COLLATE NOCASE" in sql and "json_each" not in sql:
                        captured.append((sql, tuple(params)))
                    return conn.execute(sql, params)

            spy = _SpyConn()
            with mock.patch.object(db, "_get_conn", return_value=spy):
                res = _query_single_db_tag_counts(db, ai_thresholds={"general": 0.45, "character": 0.85})

            self.assertEqual(res["blue_hair"][2], 5)
            self.assertEqual(res["blue_hair"][1], "")
            self.assertEqual(len(captured), 1)
            sql, params = captured[0]
            self.assertNotIn("translated_name", sql)

            plan_rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            plan_text = " | ".join(str(r[3]) for r in plan_rows)
            self.assertIn("COVERING INDEX idx_ai_work_tags_vocab_cover", plan_text)
            self.assertNotIn("TEMP B-TREE FOR GROUP BY", plan_text)
        finally:
            hub.close_all()

    def test_ai_tag_zh_fallback_to_tag_lexicon_when_missing_from_tag_dict(self) -> None:
        """译名等价性：AI 标签不在 tag_translations.json 中时，去掉 MAX(translated_name) 后仍从 tag_lexicon 获得中文名。"""
        from unittest import mock
        from core.tag_lexicon import AiTagLexicon

        assets_dir = os.path.join(self.root, "ai_assets")
        os.makedirs(assets_dir, exist_ok=True)
        with open(os.path.join(assets_dir, "danbooru_zh_dict.json"), "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "lexicon_only_tag": {
                        "zh": "词典独占标签",
                        "category": "general",
                        "zh_category": "通用",
                        "count": 120,
                    }
                },
                fh,
                ensure_ascii=False,
            )
        fake_lexicon = AiTagLexicon(assets_dir=assets_dir)

        class _EmptyTagDict:
            def format_translated_names_batch(self, names):
                return {}

        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "lexicon_fb.db"))
        try:
            db = hub.get_db("alpha")
            _seed_work(
                db,
                source="alpha",
                creator_handle="u1",
                work_id="w1",
                title="t1",
                ai_tags=[("lexicon_only_tag", 0.92, "general")],
            )
            with (
                mock.patch("core.nl_search.vocab.default_tag_dict", return_value=_EmptyTagDict()),
                mock.patch("core.nl_search.vocab.default_ai_tag_lexicon", return_value=fake_lexicon),
            ):
                idx = TagVocabIndex(hub, vocab_json_path="")
                snap = idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85})

            entry = snap.lookup_exact("lexicon_only_tag")
            self.assertIsNotNone(entry)
            self.assertEqual(entry.translated_name, "词典独占标签")  # type: ignore[union-attr]
            self.assertEqual(entry.translated_lower, "词典独占标签")  # type: ignore[union-attr]
            hits = snap.search_tags(["词典独占"], limit=5)
            self.assertEqual([h["tag"] for h in hits], ["lexicon_only_tag"])
        finally:
            hub.close_all()

    def test_fault_injection_tag_lexicon_failure_degrades_safely(self) -> None:
        """故障注入：tag_lexicon 加载或查询抛异常时 get_snapshot 安全降级不崩溃。"""
        from unittest import mock

        class _EmptyTagDict:
            def format_translated_names_batch(self, names):
                return {}

        class _BrokenLexicon:
            def lookup_tag(self, name: str):
                raise RuntimeError("corrupt lexicon lookup")

        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "lexicon_err.db"))
        try:
            db = hub.get_db("alpha")
            _seed_work(
                db,
                source="alpha",
                creator_handle="u1",
                work_id="w1",
                title="t1",
                ai_tags=[("solo", 0.95, "general"), ("smile", 0.88, "general")],
            )
            # 1. default_ai_tag_lexicon() 直接抛异常
            with (
                mock.patch("core.nl_search.vocab.default_tag_dict", return_value=_EmptyTagDict()),
                mock.patch("core.nl_search.vocab.default_ai_tag_lexicon", side_effect=RuntimeError("load failed")),
            ):
                snap1 = TagVocabIndex(hub, vocab_json_path="").get_snapshot(
                    ai_thresholds={"general": 0.45, "character": 0.85}
                )
            self.assertIsNotNone(snap1.lookup_exact("solo"))
            self.assertEqual(snap1.lookup_exact("solo").translated_name, "")  # type: ignore[union-attr]

            # 2. lookup_tag() 抛异常
            with (
                mock.patch("core.nl_search.vocab.default_tag_dict", return_value=_EmptyTagDict()),
                mock.patch("core.nl_search.vocab.default_ai_tag_lexicon", return_value=_BrokenLexicon()),
            ):
                snap2 = TagVocabIndex(hub, vocab_json_path="").get_snapshot(
                    ai_thresholds={"general": 0.45, "character": 0.85}
                )
            self.assertIsNotNone(snap2.lookup_exact("smile"))
            self.assertEqual(snap2.lookup_exact("smile").count, 1)  # type: ignore[union-attr]
        finally:
            hub.close_all()

    def test_lifecycle_stop_event_skips_vocab_index_and_prewarm(self) -> None:
        """故障注入：lifecycle 在 _stop_event 已置位时跳过覆盖索引补齐与词库预热。"""
        import threading
        from unittest import mock
        from core.server.lifecycle import _LifecycleMixin

        events: list[str] = []

        class _FakeDb:
            def ensure_ai_vocab_covering_index(self) -> bool:
                events.append("ensure_index")
                return True

        class _FakeHub:
            def all_dbs(self):
                events.append("all_dbs")
                return [("alpha", _FakeDb())]

        class _FakeVocabIndex:
            def get_snapshot(self, *, ai_thresholds=None):
                events.append("prewarm")
                return None

        class _FakeNlSvc:
            vocab_index = _FakeVocabIndex()

        class _FakeServer(_LifecycleMixin):
            def __init__(self) -> None:
                self._stop_event = threading.Event()
                self._stop_event.set()
                self.db = _FakeHub()
                self.nl_tag_search = _FakeNlSvc()

        srv = _FakeServer()
        with mock.patch("core.app_config.load_app_settings", return_value={"ai_tagging": {}}):
            idx_res = asyncio.run(srv._ensure_ai_vocab_covering_indexes_safe())
            pre_res = asyncio.run(srv._prewarm_nl_vocab_snapshot_safe())
        self.assertEqual(idx_res, {})
        self.assertFalse(pre_res)
        self.assertEqual(events, [])

    def test_lifecycle_single_db_index_error_isolated_and_prewarm_runs(self) -> None:
        """故障注入：lifecycle 收尾步骤中单库建索引抛异常不崩溃，不影响后续分库与词库预热。"""
        import threading
        from unittest import mock
        from core.server.lifecycle import _LifecycleMixin

        order: list[str] = []
        seen_thresholds: list[object] = []

        class _BadDb:
            def ensure_ai_vocab_covering_index(self) -> bool:
                order.append("index:bad")
                raise RuntimeError("simulated sqlite lock error")

        class _GoodDb:
            def ensure_ai_vocab_covering_index(self) -> bool:
                order.append("index:good")
                return True

        class _FakeHub:
            def all_dbs(self):
                return [("bad", _BadDb()), ("good", _GoodDb())]

        class _FakeVocabIndex:
            def get_snapshot(self, *, ai_thresholds=None):
                order.append("prewarm")
                seen_thresholds.append(ai_thresholds)
                return None

        class _FakeNlSvc:
            vocab_index = _FakeVocabIndex()

        class _FakePluginManager:
            async def start_startup_incremental_plugins(self, *, stagger_sec=0.0, stop_event=None):
                order.append("plugins")
                return []

        class _FakeServer(_LifecycleMixin):
            def __init__(self) -> None:
                self._stop_event = threading.Event()
                self.db = _FakeHub()
                self.nl_tag_search = _FakeNlSvc()
                self.plugin_manager = _FakePluginManager()

            async def _startup_auto_sync(self, *, delay_sec: float = 0.0):
                order.append(f"sync:{delay_sec}")

            async def _run_expired_trash_cleanup_safe(self):
                order.append("trash")
                return {}

            async def _cleanup_expired_migration_backups_safe(self):
                order.append("backups")
                return {}

            async def _background_warmup_search_indexes(self, *, delay_sec: float = 0.0):
                order.append(f"warmup:{delay_sec}")
                return {}

        async def _fake_sleep(sec: float) -> None:
            order.append(f"sleep:{sec}")

        srv = _FakeServer()
        fake_cfg = {"ai_tagging": {"tag_thresholds": {"general": 0.5, "character": 0.85}}}
        with (
            mock.patch("core.app_config.load_app_settings", return_value=fake_cfg),
            mock.patch("core.server.lifecycle.asyncio.sleep", side_effect=_fake_sleep),
        ):
            asyncio.run(
                srv._startup_maintenance_pipeline(
                    sync_delay_sec=15.0,
                    warmup_gap_sec=5.0,
                    plugin_stagger_sec=0.0,
                )
            )
        self.assertEqual(
            order,
            [
                "sleep:15.0",
                "index:bad",
                "sleep:0.05",
                "index:good",
                "sync:0.0",
                "trash",
                "backups",
                "plugins",
                "warmup:5.0",
                "prewarm",
            ],
        )
        self.assertEqual(seen_thresholds, [{"general": 0.5, "character": 0.85}])

    def test_disk_snapshot_restart_hydrate_exact_hit_zero_sql(self) -> None:
        """跨实例重启：hydrate_from_disk 零 SQLite 调用，随后 get_snapshot 精确命中且 0 次标签聚合查询。"""
        import threading
        from unittest import mock
        from core.nl_search import vocab as vocab_mod

        snap_path = os.path.join(self.root, "nl_vocab_snapshot.json")
        db_path = os.path.join(self.root, "disk_exact.db")
        th = {"general": 0.45, "character": 0.85}

        hub1 = MultiSourceDatabaseHub()
        hub1.register_db("alpha", db_path)
        try:
            db1 = hub1.get_db("alpha")
            _seed_work(
                db1,
                source="alpha",
                creator_handle="u1",
                work_id="w1",
                title="t1",
                native_tags=["beach", "sunset"],
                ai_tags=[("solo", 0.95, "general")],
            )
            db1._get_conn().execute("PRAGMA wal_checkpoint(TRUNCATE)")
            idx1 = TagVocabIndex(hub1, vocab_json_path="", disk_snapshot_path=snap_path)
            try:
                snap1 = idx1.get_snapshot(ai_thresholds=th)
                self.assertTrue(os.path.isfile(snap_path))
                self.assertGreaterEqual(len(snap1), 3)
                expected_items = [(e.name, e.count, e.translated_name, e.category) for e in snap1.entries]
            finally:
                idx1.close()
        finally:
            hub1.close_all()

        # 新建实例 2 模拟进程重启
        hub2 = MultiSourceDatabaseHub()
        hub2.register_db("alpha", db_path)
        try:
            idx2 = TagVocabIndex(hub2, vocab_json_path="", disk_snapshot_path=snap_path)
            try:
                sql_calls = {"agg": 0, "ver": 0}
                with (
                    mock.patch.object(
                        vocab_mod,
                        "_query_single_db_tag_counts",
                        side_effect=lambda *a, **kw: sql_calls.__setitem__("agg", sql_calls["agg"] + 1),
                    ),
                    mock.patch.object(
                        vocab_mod,
                        "_db_version_token",
                        side_effect=lambda *a, **kw: (sql_calls.__setitem__("ver", sql_calls["ver"] + 1) or (0, 1)),
                    ),
                ):
                    self.assertTrue(idx2.hydrate_from_disk(ai_thresholds=th))
                    self.assertEqual(sql_calls["agg"], 0)
                    self.assertEqual(sql_calls["ver"], 0)

                    snap2 = idx2.get_snapshot(ai_thresholds=th)
                    self.assertEqual(sql_calls["agg"], 0)
                    self.assertNotEqual(snap2.fingerprint[0], "__disk_hydrated__")
                    self.assertEqual(idx2._refreshing_scopes, set())
                    self.assertIsNotNone(snap2.lookup_exact("beach"))
                    self.assertIsNotNone(snap2.lookup_exact("solo"))
                    self.assertEqual(
                        [(e.name, e.count, e.translated_name, e.category) for e in snap2.entries],
                        expected_items,
                    )
                    # 再次查询仍命中精确指纹
                    self.assertIs(idx2.get_snapshot(ai_thresholds=th), snap2)
                    self.assertEqual(sql_calls["agg"], 0)
                    self.assertTrue(hasattr(snap2.entries[0], "__slots__"))
            finally:
                idx2.close()
        finally:
            hub2.close_all()

    def test_disk_snapshot_early_query_without_prehydrate_zero_sql(self) -> None:
        """未提前水合（启动 0.2s 抢搜）：get_snapshot 直接读盘命中，0 次标签聚合查询。"""
        from unittest import mock
        from core.nl_search import vocab as vocab_mod

        snap_path = os.path.join(self.root, "nl_vocab_early.json")
        db_path = os.path.join(self.root, "disk_early.db")
        th = {"general": 0.45, "character": 0.85}

        hub1 = MultiSourceDatabaseHub()
        hub1.register_db("alpha", db_path)
        try:
            _seed_work(
                hub1.get_db("alpha"),
                source="alpha",
                creator_handle="u1",
                work_id="w1",
                title="t1",
                native_tags=["ocean", "sky"],
            )
            hub1.get_db("alpha")._get_conn().execute("PRAGMA wal_checkpoint(TRUNCATE)")
            svc1 = NlTagSearchService(hub1, vocab_json_path="", vocab_snapshot_path=snap_path)
            try:
                svc1.vocab_index.get_snapshot(ai_thresholds=th)
            finally:
                svc1.vocab_index.close()
        finally:
            hub1.close_all()

        hub2 = MultiSourceDatabaseHub()
        hub2.register_db("alpha", db_path)
        try:
            svc2 = NlTagSearchService(hub2, vocab_json_path="", vocab_snapshot_path=snap_path)
            try:
                with mock.patch.object(
                    vocab_mod,
                    "_query_single_db_tag_counts",
                    side_effect=AssertionError("should not run SQLite tag aggregation"),
                ):
                    snap = svc2.vocab_index.get_snapshot(ai_thresholds=th)
                self.assertNotEqual(snap.fingerprint[0], "__disk_hydrated__")
                self.assertEqual(svc2.vocab_index._refreshing_scopes, set())
                self.assertIsNotNone(snap.lookup_exact("ocean"))
                self.assertIsNotNone(snap.lookup_exact("sky"))
            finally:
                svc2.vocab_index.close()
        finally:
            hub2.close_all()

    def test_disk_snapshot_offline_db_change_swr_and_refresh_persists(self) -> None:
        """离线期间 DB 变更：首次 get_snapshot 立即 SWR 返回旧快照（绕过 30s 冷却），后台刷新并覆写磁盘快照。"""
        import threading
        from unittest import mock
        from core.nl_search import vocab as vocab_mod

        snap_path = os.path.join(self.root, "nl_vocab_stale.json")
        db_path = os.path.join(self.root, "disk_stale.db")
        th = {"general": 0.45, "character": 0.85}

        hub1 = MultiSourceDatabaseHub()
        hub1.register_db("alpha", db_path)
        try:
            db1 = hub1.get_db("alpha")
            _seed_work(db1, source="alpha", creator_handle="u1", work_id="w1", title="t1", native_tags=["forest"])
            idx1 = TagVocabIndex(hub1, vocab_json_path="", disk_snapshot_path=snap_path, soft_refresh_interval_sec=30.0)
            try:
                idx1.get_snapshot(ai_thresholds=th)
            finally:
                idx1.close()
            # 模拟离线期间写入新作品并提交（变更磁盘 DB 文件大小/mtime）
            _seed_work(db1, source="alpha", creator_handle="u1", work_id="w2", title="t2", native_tags=["glacier"])
        finally:
            hub1.close_all()

        hub2 = MultiSourceDatabaseHub()
        hub2.register_db("alpha", db_path)
        try:
            idx2 = TagVocabIndex(hub2, vocab_json_path="", disk_snapshot_path=snap_path, soft_refresh_interval_sec=30.0)
            try:
                self.assertTrue(idx2.hydrate_from_disk(ai_thresholds=th))
                refresh_done = threading.Event()
                real_query = vocab_mod._query_single_db_tag_counts

                def _signal_query(*args, **kwargs):
                    res = real_query(*args, **kwargs)
                    refresh_done.set()
                    return res

                with mock.patch("core.nl_search.vocab._query_single_db_tag_counts", side_effect=_signal_query):
                    t0 = time.perf_counter()
                    snap_stale = idx2.get_snapshot(ai_thresholds=th)
                    elapsed = time.perf_counter() - t0
                    self.assertLess(elapsed, 0.2)
                    self.assertIsNotNone(snap_stale.lookup_exact("forest"))
                    self.assertIsNone(snap_stale.lookup_exact("glacier"))
                    # 必须绕过 30s 软冷却触发后台刷新
                    self.assertTrue(refresh_done.wait(timeout=3.0))

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    snap_new = idx2.get_snapshot(ai_thresholds=th)
                    if snap_new.lookup_exact("glacier") is not None and not idx2._refreshing_scopes:
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(snap_new.lookup_exact("glacier"))
                self.assertEqual(idx2._refreshing_scopes, set())
            finally:
                idx2.close()
        finally:
            hub2.close_all()

        # 验证磁盘快照已被后台刷新原子覆写，实例 3 可零 SQL 命中 glacier
        hub3 = MultiSourceDatabaseHub()
        hub3.register_db("alpha", db_path)
        try:
            idx3 = TagVocabIndex(hub3, vocab_json_path="", disk_snapshot_path=snap_path)
            try:
                with mock.patch.object(
                    vocab_mod,
                    "_query_single_db_tag_counts",
                    side_effect=AssertionError("expected refreshed disk snapshot exact hit"),
                ):
                    snap3 = idx3.get_snapshot(ai_thresholds=th)
                self.assertNotEqual(snap3.fingerprint[0], "__disk_hydrated__")
                self.assertEqual(idx3._refreshing_scopes, set())
                self.assertIsNotNone(snap3.lookup_exact("forest"))
                self.assertIsNotNone(snap3.lookup_exact("glacier"))
            finally:
                idx3.close()
        finally:
            hub3.close_all()

    def test_vocab_index_independent_pool_and_idempotent_close(self) -> None:
        """独立线程池隔离：多库查询不借用 hub._pool.submit，且 close() 幂等回收后可安全降级串行查询。"""
        from unittest import mock

        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "pool_a.db"))
        hub.register_db("beta", os.path.join(self.root, "pool_b.db"))
        try:
            _seed_work(hub.get_db("alpha"), source="alpha", creator_handle="u1", work_id="w1", title="t1", native_tags=["cat"])
            _seed_work(hub.get_db("beta"), source="beta", creator_handle="u2", work_id="w2", title="t2", native_tags=["dog"])

            class _ForbiddenPool:
                def submit(self, *args, **kwargs):
                    raise AssertionError("TagVocabIndex must not use hub._pool.submit")

            hub._pool = _ForbiddenPool()  # type: ignore[assignment]
            idx = TagVocabIndex(hub, vocab_json_path="")
            snap1 = idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85})
            self.assertIsNotNone(snap1.lookup_exact("cat"))
            self.assertIsNotNone(snap1.lookup_exact("dog"))
            self.assertIsNotNone(idx._executor)

            # 幂等 close()：清池并置位 _stop_event，阻断关闭后的在途/新增扫库
            idx.close()
            idx.close()
            self.assertIsNone(idx._executor)
            self.assertTrue(idx._stop_event.is_set())
            with self.assertRaises(InterruptedError):
                idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85}, force_refresh=True)

            # 仅线程池关闭（未置位 _stop_event）时仍可安全降级串行查询
            idx._stop_event.clear()
            snap2 = idx.get_snapshot(ai_thresholds={"general": 0.45, "character": 0.85}, force_refresh=True)
            self.assertIsNotNone(snap2.lookup_exact("cat"))
            self.assertIsNotNone(snap2.lookup_exact("dog"))
        finally:
            hub.close_all()

    def test_disk_snapshot_corrupt_or_threshold_mismatch_recovers_and_overwrites(self) -> None:
        """磁盘快照损坏或阈值变更时：自动回退 SQLite 冷建并原子覆写修复磁盘快照。"""
        from unittest import mock
        from core.nl_search import vocab as vocab_mod

        snap_path = os.path.join(self.root, "nl_vocab_repair.json")
        db_path = os.path.join(self.root, "disk_repair.db")
        th_low = {"general": 0.45, "character": 0.85}
        th_high = {"general": 0.80, "character": 0.85}

        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", db_path)
        try:
            _seed_work(
                hub.get_db("alpha"),
                source="alpha",
                creator_handle="u1",
                work_id="w1",
                title="t1",
                ai_tags=[("mid_conf", 0.60, "general"), ("high_conf", 0.92, "general")],
            )
            hub.get_db("alpha")._get_conn().execute("PRAGMA wal_checkpoint(TRUNCATE)")
            # 1. 损坏快照 -> 回退冷建并覆写修复
            with open(snap_path, "w", encoding="utf-8") as fh:
                fh.write("{corrupt-json")
            idx1 = TagVocabIndex(hub, vocab_json_path="", disk_snapshot_path=snap_path)
            try:
                snap1 = idx1.get_snapshot(ai_thresholds=th_low)
                self.assertIsNotNone(snap1.lookup_exact("mid_conf"))
                self.assertIsNotNone(snap1.lookup_exact("high_conf"))
                with open(snap_path, "r", encoding="utf-8") as fh:
                    repaired = json.load(fh)
                self.assertEqual(repaired.get("version"), 1)
            finally:
                idx1.close()

            # 2. 阈值改变 -> 失配回退冷建并覆写磁盘快照
            idx2 = TagVocabIndex(hub, vocab_json_path="", disk_snapshot_path=snap_path)
            try:
                self.assertFalse(idx2.hydrate_from_disk(ai_thresholds=th_high))
                snap2 = idx2.get_snapshot(ai_thresholds=th_high)
                self.assertIsNone(snap2.lookup_exact("mid_conf"))
                self.assertIsNotNone(snap2.lookup_exact("high_conf"))
            finally:
                idx2.close()

            # 3. 以新阈值重启实例 3 -> 零 SQL 精确命中修复后的新阈值快照
            idx3 = TagVocabIndex(hub, vocab_json_path="", disk_snapshot_path=snap_path)
            try:
                with mock.patch.object(
                    vocab_mod,
                    "_query_single_db_tag_counts",
                    side_effect=AssertionError("expected exact hit for new thresholds"),
                ):
                    snap3 = idx3.get_snapshot(ai_thresholds=th_high)
                self.assertNotEqual(snap3.fingerprint[0], "__disk_hydrated__")
                self.assertEqual(idx3._refreshing_scopes, set())
                self.assertIsNone(snap3.lookup_exact("mid_conf"))
                self.assertIsNotNone(snap3.lookup_exact("high_conf"))
            finally:
                idx3.close()
        finally:
            hub.close_all()


class TestServerNlVocabIntegration(unittest.IsolatedAsyncioTestCase):
    """服务端 1s 零 SQL 水合、snapshot 路径隔离与 stop() 线程池回收集成测试。"""

    async def test_server_derives_vocab_snapshot_path_and_closes_on_stop(self) -> None:
        from unittest import mock
        from core.server import PhanesDBCoreServer

        with tempfile.TemporaryDirectory() as tmp:
            snap_path = os.path.join(tmp, "bootstrap_snapshot.json")
            expected_vocab_path = os.path.join(tmp, "nl_vocab_snapshot.json")
            srv = PhanesDBCoreServer(
                host="127.0.0.1",
                http_port=0,
                ws_port=0,
                auto_scan_on_start=False,
                snapshot_path=snap_path,
            )
            try:
                self.assertEqual(
                    os.path.normcase(os.path.abspath(srv.nl_tag_search.vocab_index._disk_snapshot_path)),
                    os.path.normcase(os.path.abspath(expected_vocab_path)),
                )
                with mock.patch.object(
                    srv.nl_tag_search.vocab_index,
                    "close",
                    wraps=srv.nl_tag_search.vocab_index.close,
                ) as close_spy:
                    await srv.stop()
                    close_spy.assert_called_once()
                self.assertTrue(srv.nl_tag_search.vocab_index._closed)
            finally:
                if not srv._stop_event.is_set():
                    await srv.stop()

    async def test_hydrate_task_respects_stop_event_and_skips_db_queries(self) -> None:
        import asyncio
        import time
        from unittest import mock
        from core.nl_search import vocab as vocab_mod
        from core.server import PhanesDBCoreServer

        with tempfile.TemporaryDirectory() as tmp:
            snap_path = os.path.join(tmp, "bootstrap_snapshot.json")
            srv = PhanesDBCoreServer(
                host="127.0.0.1",
                http_port=0,
                ws_port=0,
                auto_scan_on_start=False,
                snapshot_path=snap_path,
            )
            try:
                # 1. _stop_event 提前置位时立即返回 False 且不调用 hydrate_from_disk / SQLite
                t0 = time.monotonic()
                task = asyncio.create_task(srv._hydrate_nl_vocab_from_disk_safe(delay_sec=5.0))
                await asyncio.sleep(0.05)
                srv._stop_event.set()
                with mock.patch.object(
                    srv.nl_tag_search.vocab_index,
                    "hydrate_from_disk",
                    side_effect=AssertionError("should not hydrate after stop_event"),
                ):
                    result = await asyncio.wait_for(task, timeout=1.0)
                self.assertFalse(result)
                self.assertLess(time.monotonic() - t0, 1.0)

                # 2. 正常触发仅调用 hydrate_from_disk，绝不触发任何 SQLite 查询
                srv._stop_event.clear()
                with (
                    mock.patch.object(
                        vocab_mod,
                        "_query_single_db_tag_counts",
                        side_effect=AssertionError("hydrate must not query SQLite"),
                    ),
                    mock.patch.object(
                        srv.nl_tag_search.vocab_index,
                        "hydrate_from_disk",
                        return_value=False,
                    ) as hydrate_spy,
                ):
                    res_normal = await srv._hydrate_nl_vocab_from_disk_safe(delay_sec=0.0)
                self.assertFalse(res_normal)
                hydrate_spy.assert_called_once()
            finally:
                await srv.stop()


class TestColdVocabLiveProbeAndInterrupt(unittest.TestCase):
    """批次 1A：冷库超时兜底 LiveProbeVocab、索引护栏、close() 中断与整体超时测试。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_slow_cold_build_falls_back_to_live_probe_and_finishes_in_background(self) -> None:
        """(a) 慢冷建超过等待预算 -> 无缝切 LiveProbeVocab，真词放行/幻觉词剔除，且后台冷建正常完成落盘。"""
        import threading
        from unittest import mock
        from core.nl_search import agent as agent_mod
        from core.nl_search import vocab as vocab_mod

        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "lp_a.db"))
        hub.register_db("beta", os.path.join(self.root, "lp_b.db"))
        snap_path = os.path.join(self.root, "lp_vocab_snapshot.json")
        try:
            _seed_work(
                hub.get_db("alpha"),
                source="alpha",
                creator_handle="c1",
                work_id="w1",
                title="t1",
                native_tags=["beach_native"],
                ai_tags=[("black_pantyhose", 0.92, "general"), ("sunset", 0.88, "general")],
            )
            _seed_work(
                hub.get_db("alpha"),
                source="alpha",
                creator_handle="c1",
                work_id="w_trash",
                title="trash",
                native_tags=["trashed_only_tag"],
                ai_tags=[("trashed_ai_tag", 0.95, "general")],
                trashed=True,
            )
            _seed_work(
                hub.get_db("beta"),
                source="beta",
                creator_handle="c2",
                work_id="w2",
                title="t2",
                native_tags=["beta_only_tag"],
            )

            release_build = threading.Event()
            build_done = threading.Event()
            real_query = vocab_mod._query_single_db_tag_counts

            def _slow_query(*args, **kwargs):
                release_build.wait(timeout=5.0)
                return real_query(*args, **kwargs)

            def _llm_handler(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content.decode("utf-8"))
                msgs = body["messages"]
                if not any(m.get("role") == "tool" for m in msgs):
                    return httpx.Response(
                        200,
                        json={
                            "model": "qwen3:8b",
                            "choices": [
                                {
                                    "finish_reason": "tool_calls",
                                    "message": {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [
                                            {
                                                "id": "tc1",
                                                "type": "function",
                                                "function": {
                                                    "name": "search_tags",
                                                    "arguments": json.dumps({"keywords": ["beach_native", "black_pantyhose", "beta_only_tag"]}),
                                                },
                                            }
                                        ],
                                    },
                                }
                            ],
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "model": "qwen3:8b",
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {
                                    "role": "assistant",
                                    "content": json.dumps(
                                        [
                                            "beach_native or beta_only_tag or trashed_only_tag",
                                            "black_pantyhose or hallucinated_fake_tag or trashed_ai_tag",
                                        ]
                                    ),
                                },
                            }
                        ],
                    },
                )

            settings = {
                "plugins_global": {
                    "llm": {
                        "api_base": "http://127.0.0.1:11434/v1",
                        "api_key": "",
                        "model": "qwen3:8b",
                        "timeout_sec": 30,
                    },
                    "nl_search": {},
                },
                "ai_tagging": {"tag_thresholds": {"general": 0.45, "character": 0.85}},
            }
            svc = NlTagSearchService(
                hub,
                settings_provider=lambda: settings,
                vocab_json_path="",
                vocab_snapshot_path=snap_path,
                client_factory=lambda cfg: AsyncLlmClient(cfg, transport=httpx.MockTransport(_llm_handler)),
            )
            orig_run_cold = svc.vocab_index._run_cold_build

            def _tracked_cold(*args, **kwargs):
                try:
                    return orig_run_cold(*args, **kwargs)
                finally:
                    build_done.set()

            try:
                with (
                    mock.patch.object(agent_mod, "COLD_VOCAB_WAIT_BUDGET_SEC", 0.15),
                    mock.patch.object(vocab_mod, "_query_single_db_tag_counts", side_effect=_slow_query),
                    mock.patch.object(svc.vocab_index, "_run_cold_build", side_effect=_tracked_cold),
                ):
                    t0 = time.monotonic()
                    # 限定 source="alpha"，验证隔离性（beta_only_tag 必须被剔除）
                    res = asyncio.run(svc.translate_query("海边黑丝", source="alpha"))
                    elapsed = time.monotonic() - t0
                    self.assertLess(elapsed, 2.0)
                    # 在冷建尚未放行前已成功返回 LiveProbe 结果
                    self.assertFalse(build_done.is_set())
                    self.assertEqual(res.boolean_query, "#beach_native #black_pantyhose")
                    self.assertIn("beta_only_tag", res.dropped_tags)
                    self.assertIn("hallucinated_fake_tag", res.dropped_tags)
                    self.assertIn("trashed_only_tag", res.dropped_tags)
                    self.assertIn("trashed_ai_tag", res.dropped_tags)

                    # 放行后台冷建，确认它未被取消并原子落盘
                    release_build.set()
                    self.assertTrue(build_done.wait(timeout=5.0))
                self.assertTrue(os.path.isfile(snap_path))
                self.assertIn("alpha", svc.vocab_index._snapshots)
            finally:
                release_build.set()
                svc.vocab_index.close()
        finally:
            hub.close_all()

    def test_schema_index_and_explain_query_plans(self) -> None:
        """(b) SCHEMA_SQL 含 idx_works_trashed；缺覆盖索引走 NOT INDEXED；LiveProbe AI 点查走索引。"""
        from unittest import mock
        from core.db.schema_sql import SCHEMA_SQL
        from core.nl_search.live_probe import LiveProbeVocab
        from core.nl_search.vocab import _query_single_db_tag_counts

        self.assertIn("idx_works_trashed", SCHEMA_SQL)
        self.assertIn("ON works(trashed_at DESC, id DESC) WHERE trashed_at > 0", SCHEMA_SQL)

        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "plan_guard.db"))
        try:
            db = hub.get_db("alpha")
            for i in range(5):
                _seed_work(
                    db,
                    source="alpha",
                    creator_handle="u1",
                    work_id=f"w{i}",
                    title=f"t{i}",
                    ai_tags=[("blue_hair", 0.9, "general"), ("long_hair", 0.82, "general")],
                )
            conn = db._get_conn()
            conn.execute("ANALYZE")

            # 1. LiveProbeVocab AI 点查必须走索引（SEARCH ... USING ... INDEX）
            captured_probe: list[tuple[str, tuple]] = []

            class _ProbeSpy:
                def execute(self, sql: str, params=()):
                    if "FROM ai_work_tags awt" in sql and "awt.tag_name = ?" in sql:
                        captured_probe.append((sql, tuple(params)))
                    return conn.execute(sql, params)

            probe = LiveProbeVocab(hub, source="alpha", ai_thresholds={"general": 0.45, "character": 0.85})
            with mock.patch.object(db, "_get_conn", return_value=_ProbeSpy()):
                self.assertIsNotNone(probe.verify_tag("blue_hair"))
            self.assertEqual(len(captured_probe), 1)
            probe_sql, probe_params = captured_probe[0]
            probe_plan = " | ".join(str(r[3]) for r in conn.execute(f"EXPLAIN QUERY PLAN {probe_sql}", probe_params).fetchall())
            self.assertIn("INDEX", probe_plan)
            self.assertIn("SEARCH", probe_plan)

            # 2. 删除覆盖索引后，vocab.py 聚合必须走 NOT INDEXED（严禁误选 idx_ai_work_tags_tag_score）
            conn.execute("DROP INDEX IF EXISTS idx_ai_work_tags_vocab_cover")
            conn.execute("ANALYZE")
            captured_agg: list[tuple[str, tuple]] = []

            class _AggSpy:
                def execute(self, sql: str, params=()):
                    if "GROUP BY awt.tag_name COLLATE NOCASE" in sql and "json_each" not in sql:
                        captured_agg.append((sql, tuple(params)))
                    return conn.execute(sql, params)

            with mock.patch.object(db, "_get_conn", return_value=_AggSpy()):
                counts = _query_single_db_tag_counts(db, ai_thresholds={"general": 0.45, "character": 0.85})
            self.assertEqual(counts["blue_hair"][2], 5)
            self.assertEqual(len(captured_agg), 1)
            agg_sql, agg_params = captured_agg[0]
            self.assertIn("NOT INDEXED", agg_sql)
            agg_plan = " | ".join(str(r[3]) for r in conn.execute(f"EXPLAIN QUERY PLAN {agg_sql}", agg_params).fetchall())
            self.assertNotIn("idx_ai_work_tags_tag_score", agg_plan)
            self.assertIn("SCAN awt", agg_plan)
        finally:
            hub.close_all()

    def test_vocab_close_interrupts_slow_sqlite_query_and_wakes_waiters(self) -> None:
        """(c) close() 能通过 interrupt()/progress_handler 打断慢 SQLite 查询并立刻唤醒等待线程。"""
        import sqlite3
        import threading
        from core.nl_search.live_probe import ActiveConnGuard, is_sqlite_interrupted
        from core.nl_search.vocab import _ColdBuildState

        db_path = os.path.join(self.root, "slow_int.db")
        conn = sqlite3.connect(db_path, check_same_thread=False)
        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", db_path)
        snap_path = os.path.join(self.root, "should_not_exist.json")
        idx = TagVocabIndex(hub, vocab_json_path="", disk_snapshot_path=snap_path)
        try:
            started = threading.Event()
            aborted = threading.Event()
            waiter_woke = threading.Event()
            errors: list[BaseException] = []

            # 放入一个在途 _ColdBuildState，验证 close() 会立即唤醒阻塞的等待线程
            fake_slot = _ColdBuildState()
            with idx._lock:
                idx._cold_builds["alpha"] = fake_slot

            def _waiter() -> None:
                fake_slot.event.wait(timeout=5.0)
                if fake_slot.event.is_set():
                    waiter_woke.set()

            def _heavy_query() -> None:
                try:
                    with ActiveConnGuard(
                        conn,
                        active_conns_lock=idx._active_conns_lock,
                        active_conns=idx._active_conns,
                        stop_event=idx._stop_event,
                    ):
                        started.set()
                        # 足够长的纯 SQLite 计算，若未打断会跑很多秒
                        conn.execute(
                            "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM cnt WHERE x < 50000000) "
                            "SELECT COUNT(*) FROM cnt"
                        ).fetchall()
                except sqlite3.OperationalError as exc:
                    if is_sqlite_interrupted(exc):
                        aborted.set()
                    else:
                        errors.append(exc)
                except InterruptedError:
                    aborted.set()
                except BaseException as exc:
                    errors.append(exc)

            tw = threading.Thread(target=_waiter, daemon=True)
            tq = threading.Thread(target=_heavy_query, daemon=True)
            tw.start()
            tq.start()
            self.assertTrue(started.wait(timeout=2.0))
            time.sleep(0.05)

            t0 = time.monotonic()
            idx.close()
            self.assertTrue(waiter_woke.wait(timeout=1.0))
            self.assertTrue(aborted.wait(timeout=2.0))
            self.assertLess(time.monotonic() - t0, 2.0)
            self.assertEqual(errors, [])
            # 确认中断不会留下任何半成品/空快照
            self.assertFalse(os.path.exists(snap_path))
            # 确认 _active_conns 已干净注销
            self.assertEqual(len(idx._active_conns), 0)
            tq.join(timeout=2.0)
            tw.join(timeout=1.0)
        finally:
            conn.close()
            hub.close_all()

    def test_total_request_timeout_triggers_llm_timeout(self) -> None:
        """(d) 多轮慢 LLM 消耗完整体预算时触发 error_code='llm_timeout'。"""
        from unittest import mock

        hub = MultiSourceDatabaseHub()
        hub.register_db("alpha", os.path.join(self.root, "timeout.db"))
        try:
            _seed_work(
                hub.get_db("alpha"),
                source="alpha",
                creator_handle="u1",
                work_id="w1",
                title="t1",
                native_tags=["beach"],
            )
            fake_now = [100.0]

            def _slow_handler(request: httpx.Request) -> httpx.Response:
                # 模拟第一轮 LLM 耗时 65s（超过 60s total_budget）
                fake_now[0] += 65.0
                return httpx.Response(
                    200,
                    json={
                        "model": "qwen3:8b",
                        "choices": [
                            {
                                "finish_reason": "tool_calls",
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "call_t1",
                                            "type": "function",
                                            "function": {
                                                "name": "search_tags",
                                                "arguments": json.dumps({"keywords": ["beach"]}),
                                            },
                                        }
                                    ],
                                },
                            }
                        ],
                    },
                )

            settings = {
                "plugins_global": {
                    "llm": {
                        "api_base": "http://127.0.0.1:11434/v1",
                        "api_key": "",
                        "model": "qwen3:8b",
                        "timeout_sec": 30,  # total_budget = min(max(30, 60), 180) = 60s
                    },
                    "nl_search": {},
                }
            }
            svc = NlTagSearchService(
                hub,
                settings_provider=lambda: settings,
                vocab_json_path="",
                client_factory=lambda cfg: AsyncLlmClient(cfg, transport=httpx.MockTransport(_slow_handler)),
            )
            try:
                with mock.patch("core.nl_search.agent.time.monotonic", side_effect=lambda: fake_now[0]):
                    with self.assertRaises(NlTagSearchError) as ctx:
                        asyncio.run(svc.translate_query("海边"))
                self.assertEqual(ctx.exception.error_code, "llm_timeout")
            finally:
                svc.vocab_index.close()
        finally:
            hub.close_all()


if __name__ == "__main__":
    unittest.main()
