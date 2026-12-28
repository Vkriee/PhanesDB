"""离线单测：JMComic 作者本子 LLM 辅助去重（Phase 1 + Phase 2：配置/参考查询/LLM 引擎/校验/缓存/故障注入）。"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

import httpx

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.db.schema_sql import SCHEMA_SQL  # noqa: E402
from plugins.jmcomic.album_downloader import load_author_local_references  # noqa: E402
from plugins.jmcomic.config import (  # noqa: E402
    MAX_LLM_CUSTOM_PROMPT_LEN,
    load_jmcomic_config,
    normalize_jmcomic_config,
    redact_secrets,
)
from plugins.jmcomic.core_hooks import normalize_config  # noqa: E402
from plugins.jmcomic.dedup import DedupPolicy  # noqa: E402
from plugins.jmcomic.llm_dedup import (  # noqa: E402
    LlmDedupError,
    _save_cache_entry,
    is_loopback_url,
    run_author_dedup_pipeline,
)

DEFAULT_CONFIG_PATH = os.path.join(PROJECT_ROOT, "plugins", "jmcomic", "default_config.json")


class TestJmcomicLlmConfigAndRedaction(unittest.TestCase):
    def _make_temp_plugin_env(
        self,
        *,
        user_cfg: dict | None = None,
        global_cfg: dict | None = None,
    ) -> tuple[tempfile.TemporaryDirectory, str, str]:
        td = tempfile.TemporaryDirectory()
        root = td.name
        plugin_dir = os.path.join(root, "plugins", "jmcomic")
        os.makedirs(plugin_dir, exist_ok=True)
        with open(DEFAULT_CONFIG_PATH, "r", encoding="utf-8") as src:
            default_data = json.load(src)
        with open(os.path.join(plugin_dir, "default_config.json"), "w", encoding="utf-8") as dst:
            json.dump(default_data, dst, ensure_ascii=False, indent=2)

        if user_cfg is not None:
            with open(os.path.join(plugin_dir, "config.json"), "w", encoding="utf-8") as f:
                json.dump(user_cfg, f, ensure_ascii=False, indent=2)

        if global_cfg is not None:
            data_dir = os.path.join(root, "data")
            os.makedirs(data_dir, exist_ok=True)
            with open(os.path.join(data_dir, "app_settings.json"), "w", encoding="utf-8") as f:
                json.dump({"plugins_global": global_cfg}, f, ensure_ascii=False, indent=2)

        return td, root, plugin_dir

    def test_global_llm_fallback_and_plugin_override_priority(self) -> None:
        """空值/null 回退至 plugins_global.llm；插件显式字段优先覆盖且不影响 network 回退。"""
        global_cfg = {
            "llm": {
                "api_base": "https://global-llm.example/v1/",
                "api_key": "sk-global-secret-111",
                "model": "deepseek-chat",
                "timeout_sec": 75,
            },
            "network": {
                "proxy": "http://127.0.0.1:7890",
                "connect_timeout": 12,
                "read_timeout": 35,
                "retry_times": 4,
            },
        }
        td1, root1, pdir1 = self._make_temp_plugin_env(global_cfg=global_cfg)
        try:
            cfg = load_jmcomic_config(pdir1, resolve_global=True, project_root=root1)
            self.assertFalse(cfg["crawler"]["author_dedup_llm_enabled"])
            self.assertEqual(cfg["crawler"]["author_dedup_llm_custom_prompt"], "")
            self.assertEqual(cfg["llm"]["api_base"], "https://global-llm.example/v1")
            self.assertEqual(cfg["llm"]["api_key"], "sk-global-secret-111")
            self.assertEqual(cfg["llm"]["model"], "deepseek-chat")
            self.assertEqual(cfg["llm"]["timeout_sec"], 75)
            # network 全局回退保持完整
            self.assertEqual(cfg["network"]["proxy"], "http://127.0.0.1:7890")
            self.assertEqual(cfg["network"]["connect_timeout"], 12.0)

            # resolve_global=False 时保留空串与 None 语义
            raw_cfg = load_jmcomic_config(pdir1, resolve_global=False, project_root=root1)
            self.assertEqual(raw_cfg["llm"]["api_base"], "")
            self.assertEqual(raw_cfg["llm"]["api_key"], "")
            self.assertEqual(raw_cfg["llm"]["model"], "")
            self.assertIsNone(raw_cfg["llm"]["timeout_sec"])
        finally:
            td1.cleanup()

        # 插件覆盖 model 与 timeout_sec，其余继续回退全局
        td2, root2, pdir2 = self._make_temp_plugin_env(
            user_cfg={
                "crawler": {
                    "author_dedup_llm_enabled": True,
                    "author_dedup_llm_custom_prompt": "  排除全彩重制版  ",
                },
                "llm": {
                    "api_base": "",
                    "api_key": "",
                    "model": "qwen2.5:14b",
                    "timeout_sec": 120,
                },
            },
            global_cfg=global_cfg,
        )
        try:
            cfg2 = load_jmcomic_config(pdir2, resolve_global=True, project_root=root2)
            self.assertTrue(cfg2["crawler"]["author_dedup_llm_enabled"])
            self.assertEqual(cfg2["crawler"]["author_dedup_llm_custom_prompt"], "排除全彩重制版")
            self.assertEqual(cfg2["llm"]["api_base"], "https://global-llm.example/v1")
            self.assertEqual(cfg2["llm"]["api_key"], "sk-global-secret-111")
            self.assertEqual(cfg2["llm"]["model"], "qwen2.5:14b")
            self.assertEqual(cfg2["llm"]["timeout_sec"], 120)
        finally:
            td2.cleanup()

    def test_timeout_null_or_blank_falls_back_and_normalize_clamps(self) -> None:
        """timeout_sec 为 null/空串/非法值时安全回退全局；越界值裁剪到 [10, 180]，prompt 截断 2000 字。"""
        global_cfg = {"llm": {"timeout_sec": 88, "model": "glm-4"}}
        td, root, pdir = self._make_temp_plugin_env(
            user_cfg={"llm": {"timeout_sec": ""}},
            global_cfg=global_cfg,
        )
        try:
            cfg = load_jmcomic_config(pdir, resolve_global=True, project_root=root)
            self.assertEqual(cfg["llm"]["timeout_sec"], 88)
        finally:
            td.cleanup()

        long_prompt = "A" * (MAX_LLM_CUSTOM_PROMPT_LEN + 350)
        norm = normalize_jmcomic_config(
            {
                "crawler": {
                    "author_dedup_llm_enabled": 1,
                    "author_dedup_llm_custom_prompt": f"  {long_prompt}  ",
                },
                "llm": {
                    "api_base": "  http://127.0.0.1:11434/v1/// ",
                    "api_key": "  ",
                    "model": "  llama3  ",
                    "timeout_sec": 999,
                },
            }
        )
        self.assertTrue(norm["crawler"]["author_dedup_llm_enabled"])
        self.assertEqual(len(norm["crawler"]["author_dedup_llm_custom_prompt"]), MAX_LLM_CUSTOM_PROMPT_LEN)
        self.assertEqual(norm["llm"]["api_base"], "http://127.0.0.1:11434/v1")
        self.assertEqual(norm["llm"]["api_key"], "")
        self.assertEqual(norm["llm"]["model"], "llama3")
        self.assertEqual(norm["llm"]["timeout_sec"], 180)

        norm_low = normalize_config({"llm": {"timeout_sec": 3}}, {})
        self.assertEqual(norm_low["llm"]["timeout_sec"], 10)

        norm_none = normalize_config({"llm": {"timeout_sec": "invalid"}}, {})
        self.assertIsNone(norm_none["llm"]["timeout_sec"])

    def test_dedup_policy_from_config_reads_llm_fields(self) -> None:
        default_policy = DedupPolicy.from_config({})
        self.assertFalse(default_policy.llm_enabled)
        self.assertEqual(default_policy.llm_custom_prompt, "")

        policy = DedupPolicy.from_config(
            {
                "crawler": {
                    "author_dedup_llm_enabled": True,
                    "author_dedup_llm_custom_prompt": "  优先保留实体单行本  ",
                }
            }
        )
        self.assertTrue(policy.llm_enabled)
        self.assertEqual(policy.llm_custom_prompt, "优先保留实体单行本")

    def test_redact_secrets_masks_llm_api_key_and_bearer(self) -> None:
        secret_key = "sk-live-jm-9876543210abcdef"
        cfg = {"llm": {"api_key": secret_key}, "auth": {"password": "pw-secret-42"}}

        raw_msg = (
            f"POST /chat/completions failed: Authorization: Bearer {secret_key}; "
            f'body={{"api_key": "{secret_key}"}}; fallback Bearer other-tok-777; '
            f"x-api-key: raw-key-888; api_key=kv-key-999"
        )
        masked = redact_secrets(raw_msg, cfg)
        self.assertNotIn(secret_key, masked)
        self.assertNotIn("other-tok-777", masked)
        self.assertNotIn("raw-key-888", masked)
        self.assertNotIn("kv-key-999", masked)
        self.assertIn("Bearer [REDACTED]", masked)

        # 不传 cfg 时也必须靠正则拦截 Authorization: Bearer / api_key / Bearer
        masked_no_cfg = redact_secrets(
            "401 Unauthorized header Authorization: Bearer sk-no-cfg-55555 and api_key=sk-kv-66666",
            None,
        )
        self.assertNotIn("sk-no-cfg-55555", masked_no_cfg)
        self.assertNotIn("sk-kv-66666", masked_no_cfg)

        # 重复调用幂等，不会破坏 [REDACTED] 标记
        self.assertEqual(redact_secrets(masked, cfg), masked)


class TestLoadAuthorLocalReferences(unittest.TestCase):
    def _seed_db(self, db_path: str) -> None:
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(SCHEMA_SQL)
            conn.execute(
                "INSERT INTO creators (source, handle, display_name) VALUES (?, ?, ?)",
                ("jmcomic", "水龍敬", "水龍敬"),
            )
            c_author_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

            conn.execute(
                "INSERT INTO creators (source, handle, display_name) VALUES (?, ?, ?)",
                ("jmcomic", "fav_0", "默认收藏夹"),
            )
            c_fav_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

            conn.execute(
                "INSERT INTO creators (source, handle, display_name) VALUES (?, ?, ?)",
                ("jmcomic", "其他作者", "其他作者"),
            )
            c_other_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

            conn.execute(
                "INSERT INTO creators (source, handle, display_name) VALUES (?, ?, ?)",
                ("ehentai", "水龍敬", "水龍敬"),
            )
            c_eh_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

            works_rows = [
                # 1. creators.handle 精确命中目标作者
                (
                    "jmcomic",
                    "100001",
                    c_author_id,
                    "水龍敬",
                    "水龍敬",
                    "[水龍敬] 作品A [中文]",
                    json.dumps([{"name": "中文", "namespace": "hashtag"}, {"name": "无修正", "namespace": ""}], ensure_ascii=False),
                    200,
                    0,
                ),
                # 2. 在收藏夹下，但 works.author_name（含社团括号与多作者）命中目标作者
                (
                    "jmcomic",
                    "100002",
                    c_fav_id,
                    "fav_0",
                    "社团X (水龍敬), 合作者Y",
                    "[水龍敬] 作品B [生肉]",
                    json.dumps(["日文", "单行本"], ensure_ascii=False),
                    300,
                    0,
                ),
                # 3. 命中但位于 exclude_album_ids 中（应排除）
                (
                    "jmcomic",
                    "100003",
                    c_author_id,
                    "水龍敬",
                    "水龍敬",
                    "[水龍敬] 已上榜作品C",
                    "[]",
                    400,
                    0,
                ),
                # 4. 已入回收站 trashed_at > 0（应排除）
                (
                    "jmcomic",
                    "100004",
                    c_author_id,
                    "水龍敬",
                    "水龍敬",
                    "[水龍敬] 回收站作品D",
                    "[]",
                    500,
                    1700000000,
                ),
                # 5. 其他作者（应排除）
                (
                    "jmcomic",
                    "100005",
                    c_other_id,
                    "其他作者",
                    "其他作者",
                    "[其他作者] 无关作品E",
                    "[]",
                    600,
                    0,
                ),
                # 6. 其他插件来源（严禁跨库混查，应排除）
                (
                    "ehentai",
                    "100006",
                    c_eh_id,
                    "水龍敬",
                    "水龍敬",
                    "[水龍敬] EH作品F",
                    "[]",
                    700,
                    0,
                ),
                # 7. 作者字段全空的收藏夹作品（绝不能误放行）
                (
                    "jmcomic",
                    "100007",
                    c_fav_id,
                    "",
                    "",
                    "未知作者作品G",
                    "[]",
                    800,
                    0,
                ),
                # 8. 同一 work_id 在不同 creator 下重复记录（应去重）
                (
                    "jmcomic",
                    "100001",
                    c_fav_id,
                    "fav_0",
                    "水龍敬",
                    "[水龍敬] 作品A 重复副本",
                    "[]",
                    100,
                    0,
                ),
            ]
            conn.executemany(
                """
                INSERT INTO works (
                    source, work_id, creator_id, author_handle, author_name,
                    title, tags_json, published_at, trashed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                works_rows,
            )
            conn.commit()
        finally:
            conn.close()

    def test_load_author_local_references_exact_match_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "jmcomic.db")
            self._seed_db(db_path)

            refs = load_author_local_references(
                db_path,
                "水龍敬",
                exclude_album_ids={"100003"},
                limit=50,
            )
            self.assertEqual([r["id"] for r in refs], ["100002", "100001"])
            self.assertEqual(refs[0]["title"], "[水龍敬] 作品B [生肉]")
            self.assertEqual(refs[0]["tags"], ["日文", "单行本"])
            self.assertTrue(refs[0]["owned"])
            self.assertTrue(refs[0]["local_only"])

            self.assertEqual(refs[1]["title"], "[水龍敬] 作品A [中文]")
            self.assertEqual(refs[1]["tags"], ["中文", "无修正"])

            # limit 上限生效
            limited = load_author_local_references(db_path, "水龍敬", exclude_album_ids={"100003"}, limit=1)
            self.assertEqual([r["id"] for r in limited], ["100002"])

    def test_load_author_local_references_fault_tolerance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1. 不存在的 DB 文件安全返回空列表
            self.assertEqual(load_author_local_references(os.path.join(td, "missing.db"), "水龍敬"), [])

            # 2. 损坏的 SQLite 文件安全返回空列表不抛异常
            broken_db = os.path.join(td, "broken.db")
            with open(broken_db, "wb") as f:
                f.write(b"not a valid sqlite file")
            self.assertEqual(load_author_local_references(broken_db, "水龍敬"), [])

            # 3. 空作者名或 limit=0 直接返回空列表
            self.assertEqual(load_author_local_references(broken_db, "   "), [])
            self.assertEqual(load_author_local_references(broken_db, "水龍敬", limit=0), [])


class TestJmcomicLlmDedupPipeline(unittest.IsolatedAsyncioTestCase):
    def _base_cfg(self, *, model: str = "deepseek-chat", api_key: str = "sk-test-secret-xyz") -> dict:
        return {
            "llm": {
                "api_base": "https://api.example.com/v1",
                "api_key": api_key,
                "model": model,
                "timeout_sec": 30,
            },
            "network": {
                "proxy": "http://127.0.0.1:7890",
            },
        }

    async def test_cross_language_anthology_local_only_and_think_tags(self) -> None:
        """覆盖：规则初筛 + 跨语言译名合并 + 合集覆盖分篇/保留番外 + local_only 命中 + <think> 与围栏兼容。"""
        raw_items = [
            # 同标题规则初筛：200001（中文无修）应被规则直接压过 200002（生肉）
            ("200001", {"name": "[水龍敬] 夏日海滩 [中文][无修正]", "author": "水龍敬", "tags": ["中文", "无修正"]}),
            ("200002", {"name": "[水龍敬] 夏日海滩 [生肉]", "author": "水龍敬", "tags": ["日文"]}),
            # 跨语言异名：200003 为同一作品的日文原名，规则无法聚合，由 LLM 合并丢弃
            ("200003", {"name": "[水龍敬] サマービーチ [日本語]", "author": "水龍敬", "tags": ["生肉"]}),
            # 合集覆盖分篇 vs 独立番外：200004（前篇）被 200005（完整合集）覆盖；200006（番外）应保留
            ("200004", {"name": "[水龍敬] 学园物语 前篇 [中文]", "author": "水龍敬", "tags": ["中文"]}),
            ("200005", {"name": "[水龍敬] 学园物语 前后篇完整合集 [中文][无修正]", "author": "水龍敬", "tags": ["中文", "无修正"]}),
            ("200006", {"name": "[水龍敬] 学园物语 番外篇 [中文]", "author": "水龍敬", "tags": ["中文"]}),
            # 线上生肉 200007 与本地未上榜参考 100099 为同一作品，命中 local_only 跳过线上旧版
            ("200007", {"name": "[水龍敬] 温泉旅馆 [生肉]", "author": "水龍敬", "tags": ["日文"]}),
            # 非目标作者（被精确作者过滤）
            ("299999", {"name": "[其他作者] 混入作品", "author": "其他作者", "tags": []}),
        ]
        local_refs = [
            {
                "id": "100099",
                "title": "[水龍敬] 温泉旅馆 [中文][无修正]",
                "tags": ["中文", "无修正"],
                "owned": True,
                "local_only": True,
            }
        ]
        seen_messages: list[list[dict]] = []

        async def fake_llm(messages: list[dict]) -> str:
            seen_messages.append(messages)
            return (
                "<think>200003 与 200001 为同作；200004 被 200005 合集覆盖；"
                "200006 为番外保留；200007 已有本地更优版 100099。</think>\n"
                "```json\n"
                + json.dumps(
                    {
                        "drops": [
                            {
                                "dropped_id": "200003",
                                "kept_id": "200001",
                                "drop_type": "duplicate",
                                "reason": "与 #200001 为中日文同作，#200001 为中文无修正版",
                            },
                            {
                                "dropped_id": "200004",
                                "kept_id": "200005",
                                "drop_type": "duplicate",
                                "reason": "#200005 完整合集已明确覆盖前篇",
                            },
                            {
                                "dropped_id": "200007",
                                "kept_id": "100099",
                                "drop_type": "duplicate",
                                "reason": "本地库已有中文无修正版 #100099",
                            },
                        ]
                    },
                    ensure_ascii=False,
                )
                + "\n```"
            )

        with tempfile.TemporaryDirectory() as td:
            cache_file = os.path.join(td, "llm_dedup_cache.json")
            policy = DedupPolicy(enabled=True, llm_enabled=True, preferred_language="zh", prefer_uncensored=True)
            res = await run_author_dedup_pipeline(
                raw_items,
                target_author="水龍敬",
                policy=policy,
                cfg=self._base_cfg(),
                owned_album_ids={"200001"},
                local_references=local_refs,
                llm_client=fake_llm,
                cache_path=cache_file,
            )

            self.assertEqual(res.filtered_by_author, 1)
            self.assertEqual([d["dropped_id"] for d in res.rule_dropped], ["200002"])
            self.assertEqual([aid for aid, _ in res.selected], ["200001", "200005", "200006"])
            self.assertTrue(res.llm_invoked)
            self.assertFalse(res.cache_hit)
            self.assertEqual(res.model_used, "deepseek-chat")
            self.assertEqual(len(seen_messages), 1)

            # 确认规则初筛掉的 200002 不会重复传入 LLM，且 200001 标记 owned=True
            user_payload = json.loads(seen_messages[0][1]["content"])
            online_ids = [x["id"] for x in user_payload["online_candidates"]]
            self.assertNotIn("200002", online_ids)
            owned_map = {x["id"]: x["owned"] for x in user_payload["online_candidates"]}
            self.assertTrue(owned_map["200001"])
            self.assertFalse(owned_map["200005"])

            drops_by_id = {d["dropped_id"]: d for d in res.llm_dropped}
            self.assertEqual(set(drops_by_id.keys()), {"200003", "200004", "200007"})
            self.assertFalse(drops_by_id["200003"]["kept_is_local_only"])
            self.assertTrue(drops_by_id["200007"]["kept_is_local_only"])
            self.assertEqual(drops_by_id["200007"]["kept_title"], "[水龍敬] 温泉旅馆 [中文][无修正]")

    async def test_custom_exclusion_allowed_when_custom_prompt_provided(self) -> None:
        raw_items = [
            ("300001", {"name": "[水龍敬] 作品甲 [中文]", "author": "水龍敬", "tags": ["中文"]}),
            ("300002", {"name": "[水龍敬] 作品乙 [全彩重制版]", "author": "水龍敬", "tags": ["全彩"]}),
        ]

        async def fake_llm(messages: list[dict]) -> str:
            self.assertIn("排除全彩重制版", messages[0]["content"])
            return json.dumps(
                {
                    "drops": [
                        {
                            "dropped_id": "300002",
                            "kept_id": None,
                            "drop_type": "custom_exclusion",
                            "reason": "命中用户补充规则：排除全彩重制版",
                        }
                    ]
                },
                ensure_ascii=False,
            )

        with tempfile.TemporaryDirectory() as td:
            policy = DedupPolicy(
                enabled=True,
                llm_enabled=True,
                llm_custom_prompt="排除全彩重制版",
            )
            res = await run_author_dedup_pipeline(
                raw_items,
                target_author="水龍敬",
                policy=policy,
                cfg=self._base_cfg(),
                llm_client=fake_llm,
                cache_path=os.path.join(td, "cache.json"),
            )
            self.assertEqual([aid for aid, _ in res.selected], ["300001"])
            self.assertEqual(len(res.llm_dropped), 1)
            self.assertEqual(res.llm_dropped[0]["drop_type"], "custom_exclusion")
            self.assertIsNone(res.llm_dropped[0]["kept_id"])
            self.assertEqual(res.llm_dropped[0]["kept_title"], "")
            self.assertFalse(res.llm_dropped[0]["kept_is_local_only"])

    async def test_cache_hit_invalidation_bypass_and_eviction(self) -> None:
        raw_items = [
            ("400001", {"name": "[作者A] 作品1 [中文]", "author": "作者A", "tags": ["中文"]}),
            ("400002", {"name": "[作者A] Work 1 [Raw]", "author": "作者A", "tags": ["生肉"]}),
        ]
        call_count = 0

        async def fake_llm(_messages: list[dict]) -> str:
            nonlocal call_count
            call_count += 1
            return json.dumps(
                {
                    "drops": [
                        {
                            "dropped_id": "400002",
                            "kept_id": "400001",
                            "drop_type": "duplicate",
                            "reason": "同作生肉版",
                        }
                    ]
                },
                ensure_ascii=False,
            )

        with tempfile.TemporaryDirectory() as td:
            cache_file = os.path.join(td, "llm_dedup_cache.json")
            policy = DedupPolicy(enabled=True, llm_enabled=True)

            # 第 1 次：未命中缓存，写盘
            res1 = await run_author_dedup_pipeline(
                raw_items,
                target_author="作者A",
                policy=policy,
                cfg=self._base_cfg(),
                llm_client=fake_llm,
                cache_path=cache_file,
            )
            self.assertFalse(res1.cache_hit)
            self.assertEqual(call_count, 1)
            self.assertTrue(os.path.isfile(cache_file))

            # 第 2 次（顺序颠倒但集合一致）：0 调用命中缓存
            res2 = await run_author_dedup_pipeline(
                list(reversed(raw_items)),
                target_author="作者A",
                policy=policy,
                cfg=self._base_cfg(),
                llm_client=fake_llm,
                cache_path=cache_file,
            )
            self.assertTrue(res2.cache_hit)
            self.assertEqual(call_count, 1)
            self.assertEqual([aid for aid, _ in res2.selected], ["400001"])

            # 预演模式 bypass_cache=True：跳过缓存实时调用，不覆盖缓存
            res_preview = await run_author_dedup_pipeline(
                raw_items,
                target_author="作者A",
                policy=policy,
                cfg=self._base_cfg(),
                bypass_cache=True,
                llm_client=fake_llm,
                cache_path=cache_file,
            )
            self.assertFalse(res_preview.cache_hit)
            self.assertEqual(call_count, 2)

            # 修改补充偏好：缓存自动失效
            policy_changed = DedupPolicy(enabled=True, llm_enabled=True, llm_custom_prompt="保留原版")
            res3 = await run_author_dedup_pipeline(
                raw_items,
                target_author="作者A",
                policy=policy_changed,
                cfg=self._base_cfg(),
                llm_client=fake_llm,
                cache_path=cache_file,
            )
            self.assertFalse(res3.cache_hit)
            self.assertEqual(call_count, 3)

            # 新增作品：缓存自动失效
            raw_items_new = raw_items + [
                ("400003", {"name": "[作者A] 新作3 [中文]", "author": "作者A", "tags": ["中文"]})
            ]
            res4 = await run_author_dedup_pipeline(
                raw_items_new,
                target_author="作者A",
                policy=policy,
                cfg=self._base_cfg(),
                llm_client=fake_llm,
                cache_path=cache_file,
            )
            self.assertFalse(res4.cache_hit)
            self.assertEqual(call_count, 4)

            # 淘汰策略验证（max_entries=2）
            evict_file = os.path.join(td, "evict.json")
            _save_cache_entry(evict_file, "k1", {"updated_at": 100.0, "drops": []}, max_entries=2)
            _save_cache_entry(evict_file, "k2", {"updated_at": 200.0, "drops": []}, max_entries=2)
            _save_cache_entry(evict_file, "k3", {"updated_at": 300.0, "drops": []}, max_entries=2)
            with open(evict_file, "r", encoding="utf-8") as f:
                evicted = json.load(f)
            self.assertEqual(set(evicted["entries"].keys()), {"k2", "k3"})

    async def test_skip_llm_when_disabled_or_trivial_single_item(self) -> None:
        called = False

        async def should_not_call(_messages: list[dict]) -> str:
            nonlocal called
            called = True
            return '{"drops": []}'

        raw_items = [("500001", {"name": "[作者B] 唯一作品", "author": "作者B", "tags": []})]

        # 1. LLM 关闭
        res_off = await run_author_dedup_pipeline(
            raw_items + [("500002", {"name": "[作者B] 另一作品", "author": "作者B", "tags": []})],
            target_author="作者B",
            policy=DedupPolicy(enabled=True, llm_enabled=False),
            cfg=self._base_cfg(),
            llm_client=should_not_call,
        )
        self.assertFalse(res_off.llm_invoked)
        self.assertFalse(called)

        # 2. 仅 1 部线上作品且无 local_references 且无 custom_prompt
        res_single = await run_author_dedup_pipeline(
            raw_items,
            target_author="作者B",
            policy=DedupPolicy(enabled=True, llm_enabled=True),
            cfg=self._base_cfg(),
            llm_client=should_not_call,
        )
        self.assertFalse(res_single.llm_invoked)
        self.assertFalse(called)


class TestJmcomicLlmDedupFaultInjection(unittest.IsolatedAsyncioTestCase):
    """Phase 2 全部 7 类故障注入回归用例。"""

    def _pair_items(self) -> list[tuple[str, dict]]:
        return [
            ("600001", {"name": "[作者C] 作品一 [中文]", "author": "作者C", "tags": ["中文"]}),
            ("600002", {"name": "[作者C] 作品二 [生肉]", "author": "作者C", "tags": ["日文"]}),
        ]

    async def test_fault_1_timeout_and_network_error_redact_api_key(self) -> None:
        """故障注入 #1：超时 / 网络异常 -> 抛 LlmDedupError，且错误信息绝不含 api_key。"""
        secret_key = "sk-fault-timeout-secret-99999"
        cfg = {
            "llm": {
                "api_base": "https://api.example.com/v1",
                "api_key": secret_key,
                "model": "gpt-4o-mini",
                "timeout_sec": 15,
            }
        }

        class TimeoutAsyncClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, *args, **kwargs):
                raise httpx.ReadTimeout(f"read timeout with Authorization: Bearer {secret_key}")

        with mock.patch("plugins.jmcomic.llm_dedup.httpx.AsyncClient", TimeoutAsyncClient):
            with self.assertRaises(LlmDedupError) as ctx:
                await run_author_dedup_pipeline(
                    self._pair_items(),
                    target_author="作者C",
                    policy=DedupPolicy(enabled=True, llm_enabled=True),
                    cfg=cfg,
                    bypass_cache=True,
                )
        self.assertIn("超时", str(ctx.exception))
        self.assertNotIn(secret_key, str(ctx.exception))

        class ConnectErrAsyncClient(TimeoutAsyncClient):
            async def post(self, *args, **kwargs):
                raise httpx.ConnectError(f"failed api_key={secret_key}")

        with mock.patch("plugins.jmcomic.llm_dedup.httpx.AsyncClient", ConnectErrAsyncClient):
            with self.assertRaises(LlmDedupError) as ctx2:
                await run_author_dedup_pipeline(
                    self._pair_items(),
                    target_author="作者C",
                    policy=DedupPolicy(enabled=True, llm_enabled=True),
                    cfg=cfg,
                    bypass_cache=True,
                )
        self.assertNotIn(secret_key, str(ctx2.exception))

    async def test_fault_2_http_429_and_502_and_400_response_format_fallback(self) -> None:
        """故障注入 #2：HTTP 429 / 502 抛 LlmDedupError（脱敏）；HTTP 400 自动去掉 response_format 重试。"""
        secret_key = "sk-http-err-secret-88888"
        cfg = {
            "llm": {
                "api_base": "https://api.example.com/v1",
                "api_key": secret_key,
                "model": "deepseek-chat",
                "timeout_sec": 20,
            }
        }

        for code in (429, 502):
            def _make_client(status_code: int):
                class ErrClient:
                    def __init__(self, **_kwargs):
                        pass

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        return False

                    async def post(self, url, **_kwargs):
                        return httpx.Response(
                            status_code,
                            text=f"upstream error api_key={secret_key}",
                            request=httpx.Request("POST", url),
                        )

                return ErrClient

            with mock.patch("plugins.jmcomic.llm_dedup.httpx.AsyncClient", _make_client(code)):
                with self.assertRaises(LlmDedupError) as ctx:
                    await run_author_dedup_pipeline(
                        self._pair_items(),
                        target_author="作者C",
                        policy=DedupPolicy(enabled=True, llm_enabled=True),
                        cfg=cfg,
                        bypass_cache=True,
                    )
            self.assertIn(f"HTTP {code}", str(ctx.exception))
            self.assertNotIn(secret_key, str(ctx.exception))

        # response_format 触发 400 时自动去除该字段重试一次并成功
        seen_payloads: list[dict] = []

        class Fallback400Client:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, **kwargs):
                payload = kwargs.get("json") or {}
                seen_payloads.append(payload)
                if "response_format" in payload:
                    return httpx.Response(
                        400,
                        text='{"error": "response_format not supported"}',
                        request=httpx.Request("POST", url),
                    )
                return httpx.Response(
                    200,
                    json={"choices": [{"finish_reason": "stop", "message": {"content": '{"drops": []}'}}]},
                    request=httpx.Request("POST", url),
                )

        with mock.patch("plugins.jmcomic.llm_dedup.httpx.AsyncClient", Fallback400Client):
            res = await run_author_dedup_pipeline(
                self._pair_items(),
                target_author="作者C",
                policy=DedupPolicy(enabled=True, llm_enabled=True),
                cfg=cfg,
                bypass_cache=True,
            )
        self.assertEqual(len(seen_payloads), 2)
        self.assertIn("response_format", seen_payloads[0])
        self.assertNotIn("response_format", seen_payloads[1])
        self.assertEqual(len(res.selected), 2)

    async def test_fault_3_invalid_json_auto_retry_success_and_double_failure(self) -> None:
        """故障注入 #3：非法 JSON / 拒答 -> 自动重试 1 次成功；二次仍失败抛 LlmDedupError。"""
        attempts = 0

        async def flaky_then_ok(messages: list[dict]) -> str:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return "抱歉，我暂时无法整理这些内容。"
            # 第 2 次应包含纠错提示
            self.assertGreaterEqual(len(messages), 4)
            return json.dumps(
                {
                    "drops": [
                        {
                            "dropped_id": "600002",
                            "kept_id": "600001",
                            "drop_type": "duplicate",
                            "reason": "重复生肉版",
                        }
                    ]
                },
                ensure_ascii=False,
            )

        res = await run_author_dedup_pipeline(
            self._pair_items(),
            target_author="作者C",
            policy=DedupPolicy(enabled=True, llm_enabled=True),
            bypass_cache=True,
            llm_client=flaky_then_ok,
        )
        self.assertEqual(attempts, 2)
        self.assertEqual([aid for aid, _ in res.selected], ["600001"])

        # 二次均非法 JSON -> 抛出 LlmDedupError
        fail_count = 0

        async def always_bad(_messages: list[dict]) -> str:
            nonlocal fail_count
            fail_count += 1
            return "not-a-json-reply"

        with self.assertRaises(LlmDedupError) as ctx:
            await run_author_dedup_pipeline(
                self._pair_items(),
                target_author="作者C",
                policy=DedupPolicy(enabled=True, llm_enabled=True),
                bypass_cache=True,
                llm_client=always_bad,
            )
        self.assertEqual(fail_count, 2)
        self.assertIn("合法去重结果", str(ctx.exception))

        # 上游 finish_reason=content_filter 也触发重试 1 次并在仍拦截时抛清晰错误
        cf_calls = 0

        class ContentFilterClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, **_kwargs):
                nonlocal cf_calls
                cf_calls += 1
                return httpx.Response(
                    200,
                    json={"choices": [{"finish_reason": "content_filter", "message": {"content": ""}}]},
                    request=httpx.Request("POST", url),
                )

        cf_cfg = {
            "llm": {
                "api_base": "https://api.example.com/v1",
                "api_key": "sk-cf-test",
                "model": "gpt-4o-mini",
            }
        }
        with mock.patch("plugins.jmcomic.llm_dedup.httpx.AsyncClient", ContentFilterClient):
            with self.assertRaises(LlmDedupError) as ctx_cf:
                await run_author_dedup_pipeline(
                    self._pair_items(),
                    target_author="作者C",
                    policy=DedupPolicy(enabled=True, llm_enabled=True),
                    cfg=cf_cfg,
                    bypass_cache=True,
                )
        self.assertEqual(cf_calls, 2)
        self.assertIn("content_filter", str(ctx_cf.exception))

    async def test_fault_4_hallucinated_ids_self_drop_and_cycle_blocked(self) -> None:
        """故障注入 #4：幻觉 dropped_id / 幻觉 kept_id / 自指 / 成环 / 链式互删 / 丢弃 local_only 全部拦截。"""
        bad_outputs = [
            # 1. 幻觉 dropped_id
            {"drops": [{"dropped_id": "999999", "kept_id": "600001", "drop_type": "duplicate", "reason": "幻觉"}]},
            # 2. 幻觉 kept_id
            {"drops": [{"dropped_id": "600002", "kept_id": "888888", "drop_type": "duplicate", "reason": "幻觉"}]},
            # 3. 自指 A -> A
            {"drops": [{"dropped_id": "600001", "kept_id": "600001", "drop_type": "duplicate", "reason": "自指"}]},
            # 4. 环形互删 A -> B 且 B -> A
            {
                "drops": [
                    {"dropped_id": "600001", "kept_id": "600002", "drop_type": "duplicate", "reason": "环1"},
                    {"dropped_id": "600002", "kept_id": "600001", "drop_type": "duplicate", "reason": "环2"},
                ]
            },
            # 5. 链式丢弃：600002 -> 600001，同时 600001 -> 100001（kept_id 600001 也在 dropped_id 中）
            {
                "drops": [
                    {"dropped_id": "600002", "kept_id": "600001", "drop_type": "duplicate", "reason": "链1"},
                    {"dropped_id": "600001", "kept_id": "100001", "drop_type": "duplicate", "reason": "链2"},
                ]
            },
            # 6. 试图丢弃 local_only 参考条目
            {"drops": [{"dropped_id": "100001", "kept_id": "600001", "drop_type": "duplicate", "reason": "越权删本地"}]},
        ]
        local_refs = [{"id": "100001", "title": "本地旧作", "tags": [], "owned": True, "local_only": True}]

        for bad_obj in bad_outputs:
            payload_str = json.dumps(bad_obj, ensure_ascii=False)
            with self.assertRaises(LlmDedupError):
                await run_author_dedup_pipeline(
                    self._pair_items(),
                    target_author="作者C",
                    policy=DedupPolicy(enabled=True, llm_enabled=True),
                    local_references=local_refs,
                    bypass_cache=True,
                    llm_client=lambda _m, s=payload_str: s,
                )

    async def test_fault_5_custom_exclusion_blocked_without_custom_prompt(self) -> None:
        """故障注入 #5：未填 custom_prompt 时返回 custom_exclusion 必须拦截。"""
        bad_reply = json.dumps(
            {
                "drops": [
                    {
                        "dropped_id": "600002",
                        "kept_id": None,
                        "drop_type": "custom_exclusion",
                        "reason": "画风不推荐",
                    }
                ]
            },
            ensure_ascii=False,
        )
        with self.assertRaises(LlmDedupError) as ctx:
            await run_author_dedup_pipeline(
                self._pair_items(),
                target_author="作者C",
                policy=DedupPolicy(enabled=True, llm_enabled=True, llm_custom_prompt=""),
                bypass_cache=True,
                llm_client=lambda _m: bad_reply,
            )
        self.assertIn("custom_exclusion", str(ctx.exception))

    async def test_fault_6_loopback_no_key_trust_env_false_and_remote_requires_key(self) -> None:
        """故障注入 #6：127.0.0.1 免 Key 且强制 trust_env=False 绕过代理；远程缺 Key 明确报错。"""
        self.assertTrue(is_loopback_url("http://127.0.0.1:11434/v1"))
        self.assertTrue(is_loopback_url("http://localhost:1234/v1"))
        self.assertTrue(is_loopback_url("http://[::1]:11434/v1"))
        self.assertFalse(is_loopback_url("https://api.openai.com/v1"))

        captured_init: list[dict] = []
        captured_headers: list[dict] = []

        class CaptureClient:
            def __init__(self, **kwargs):
                captured_init.append(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, **kwargs):
                captured_headers.append(kwargs.get("headers") or {})
                return httpx.Response(
                    200,
                    json={"choices": [{"finish_reason": "stop", "message": {"content": '{"drops": []}'}}]},
                    request=httpx.Request("POST", url),
                )

        local_cfg = {
            "llm": {
                "api_base": "http://127.0.0.1:11434/v1",
                "api_key": "",
                "model": "qwen2.5:14b",
                "timeout_sec": 45,
            },
            "network": {
                "proxy": "http://127.0.0.1:7890",
            },
        }
        with mock.patch("plugins.jmcomic.llm_dedup.httpx.AsyncClient", CaptureClient):
            res = await run_author_dedup_pipeline(
                self._pair_items(),
                target_author="作者C",
                policy=DedupPolicy(enabled=True, llm_enabled=True),
                cfg=local_cfg,
                bypass_cache=True,
            )

        self.assertEqual(len(res.selected), 2)
        self.assertEqual(len(captured_init), 1)
        self.assertIs(captured_init[0].get("trust_env"), False)
        self.assertNotIn("proxy", captured_init[0])
        self.assertNotIn("Authorization", captured_headers[0])

        # 远程地址未配置 api_key 必须直接报错
        remote_no_key_cfg = {
            "llm": {
                "api_base": "https://api.example.com/v1",
                "api_key": "",
                "model": "deepseek-chat",
            }
        }
        with self.assertRaises(LlmDedupError) as ctx:
            await run_author_dedup_pipeline(
                self._pair_items(),
                target_author="作者C",
                policy=DedupPolicy(enabled=True, llm_enabled=True),
                cfg=remote_no_key_cfg,
                bypass_cache=True,
            )
        self.assertIn("API Key", str(ctx.exception))

        # 远程地址带独立 LLM proxy 时正确透传 proxy 并设 trust_env=False
        captured_init.clear()
        captured_headers.clear()
        remote_proxy_cfg = {
            "llm": {
                "api_base": "https://api.example.com/v1",
                "api_key": "sk-remote-ok",
                "model": "deepseek-chat",
                "proxy": "http://127.0.0.1:7890",
            },
            "network": {"proxy": "http://127.0.0.1:9999"},
        }
        with mock.patch("plugins.jmcomic.llm_dedup.httpx.AsyncClient", CaptureClient):
            await run_author_dedup_pipeline(
                self._pair_items(),
                target_author="作者C",
                policy=DedupPolicy(enabled=True, llm_enabled=True),
                cfg=remote_proxy_cfg,
                bypass_cache=True,
            )
        self.assertEqual(captured_init[0].get("proxy"), "http://127.0.0.1:7890")
        self.assertEqual(captured_headers[0].get("Authorization"), "Bearer sk-remote-ok")

    async def test_fault_7_corrupted_cache_file_recovers_and_rebuilds(self) -> None:
        """故障注入 #7：损坏的缓存 JSON 文件 -> 容错降级未命中并安全原子重建。"""
        with tempfile.TemporaryDirectory() as td:
            cache_file = os.path.join(td, "llm_dedup_cache.json")
            with open(cache_file, "w", encoding="utf-8") as f:
                f.write("{corrupted json half-written...")

            calls = 0

            async def ok_llm(_messages: list[dict]) -> str:
                nonlocal calls
                calls += 1
                return json.dumps(
                    {
                        "drops": [
                            {
                                "dropped_id": "600002",
                                "kept_id": "600001",
                                "drop_type": "duplicate",
                                "reason": "重复版",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )

            res = await run_author_dedup_pipeline(
                self._pair_items(),
                target_author="作者C",
                policy=DedupPolicy(enabled=True, llm_enabled=True),
                llm_client=ok_llm,
                cache_path=cache_file,
            )
            self.assertEqual(calls, 1)
            self.assertFalse(res.cache_hit)
            self.assertEqual([aid for aid, _ in res.selected], ["600001"])

            # 确认缓存已重建为合法 JSON，且无残留 .tmp 文件
            with open(cache_file, "r", encoding="utf-8") as f:
                rebuilt = json.load(f)
            self.assertEqual(rebuilt["version"], 1)
            self.assertEqual(len(rebuilt["entries"]), 1)
            tmp_files = [n for n in os.listdir(td) if n.endswith(".tmp")]
            self.assertEqual(tmp_files, [])

            # 再次调用应直接命中重建后的缓存
            res2 = await run_author_dedup_pipeline(
                self._pair_items(),
                target_author="作者C",
                policy=DedupPolicy(enabled=True, llm_enabled=True),
                llm_client=ok_llm,
                cache_path=cache_file,
            )
            self.assertTrue(res2.cache_hit)
            self.assertEqual(calls, 1)


class TestPhase4PluginActionAndPreview(unittest.IsolatedAsyncioTestCase):
    """阶段 4：通用插件动作路由、JMComic 预演 Hook 与配置 Schema 验证。"""

    def _make_fake_ctx(
        self,
        *,
        plugin_manager: Any,
        path: str,
        method: str = "POST",
        body: dict[str, Any] | None = None,
    ) -> tuple[Any, list[tuple[int, Any]]]:
        from core.routes import RequestContext

        sent: list[tuple[int, Any]] = []

        class FakeServer:
            def __init__(self, pm: Any) -> None:
                self.plugin_manager = pm
                self.settings: dict[str, Any] = {}
                self.db = None

            async def _send_json(self, _writer, payload, *, status=200, **_kwargs):
                sent.append((status, payload))

        raw = json.dumps(body if body is not None else {}, ensure_ascii=False).encode("utf-8")
        ctx = RequestContext(
            server=FakeServer(plugin_manager),  # type: ignore[arg-type]
            method=method,
            path=path,
            qs={},
            headers={},
            body_bytes=raw,
            writer=None,  # type: ignore[arg-type]
            keep_alive=False,
        )
        return ctx, sent

    async def test_generic_plugin_action_route_restores_masked_secrets_and_stays_readonly(self) -> None:
        from core.plugin_manager.helpers import SECRET_MASK_SENTINEL
        from core.routes.plugins import handle_plugin_routes

        captured: dict[str, Any] = {}

        async def fake_run_action(action: str, payload: dict, cfg: dict, ctx: dict) -> dict:
            captured["action"] = action
            captured["payload"] = payload
            captured["cfg"] = cfg
            captured["ctx"] = ctx
            return {"echo": payload.get("target"), "model": (cfg.get("llm") or {}).get("model")}

        with tempfile.TemporaryDirectory() as td:
            data_dir = os.path.join(td, "data")
            os.makedirs(data_dir, exist_ok=True)
            cfg_path = os.path.join(data_dir, "config.json")
            disk_cfg = {
                "llm": {
                    "api_base": "https://disk.example.com/v1",
                    "api_key": "sk-real-disk-secret-9999",
                    "model": "disk-model",
                    "timeout_sec": 45,
                },
                "crawler": {"author_dedup_llm_enabled": False},
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(disk_cfg, f)

            schema = {
                "pages": [
                    {
                        "id": "t",
                        "sections": [
                            {
                                "id": "m",
                                "fields": [
                                    {
                                        "key": "llm.api_key",
                                        "type": "secret_text",
                                        "mask_in_response": True,
                                    }
                                ],
                            }
                        ],
                    }
                ]
            }

            class FakePlugin:
                id = "demo"
                source = "demo"
                plugin_dir = td
                db_path = os.path.join(data_dir, "demo.db")
                project_root = td

                def load_raw_config(self):
                    with open(cfg_path, "r", encoding="utf-8") as f:
                        return json.load(f)

                def load_config(self, *, resolve_global=True):
                    return self.load_raw_config()

                def load_schema(self):
                    return schema

                def get_library_path(self):
                    return os.path.join(td, "lib")

                def get_hooks(self):
                    return {"run_action": fake_run_action}

            class FakePM:
                def get_plugin(self, pid: str):
                    if pid != "demo":
                        raise KeyError(f"未找到爬虫插件: {pid}")
                    return FakePlugin()

            ctx, sent = self._make_fake_ctx(
                plugin_manager=FakePM(),
                path="/api/plugins/demo/actions/preview_demo",
                body={
                    "payload": {"target": "测试作者"},
                    "config_override": {
                        "llm": {
                            "api_key": SECRET_MASK_SENTINEL,
                            "model": "override-model",
                        },
                        "crawler": {"author_dedup_llm_enabled": True},
                    },
                },
            )
            handled = await handle_plugin_routes(ctx)
            self.assertTrue(handled)
            self.assertEqual(len(sent), 1)
            status, resp = sent[0]
            self.assertEqual(status, 200)
            self.assertTrue(resp["ok"])
            self.assertEqual(resp["status"], "ok")
            self.assertEqual(resp["data"]["echo"], "测试作者")
            self.assertEqual(resp["data"]["model"], "override-model")
            # 脱敏哨兵应还原为磁盘真实密钥，且不落盘覆盖原配置
            self.assertEqual(captured["cfg"]["llm"]["api_key"], "sk-real-disk-secret-9999")
            self.assertTrue(captured["cfg"]["crawler"]["author_dedup_llm_enabled"])
            with open(cfg_path, "r", encoding="utf-8") as f:
                after_disk = json.load(f)
            self.assertFalse(after_disk["crawler"]["author_dedup_llm_enabled"])
            self.assertEqual(after_disk["llm"]["model"], "disk-model")

            # 非法动作名 -> 400
            ctx_bad, sent_bad = self._make_fake_ctx(
                plugin_manager=FakePM(),
                path="/api/plugins/demo/actions/BadAction!",
            )
            await handle_plugin_routes(ctx_bad)
            self.assertEqual(sent_bad[0][0], 400)

            # 不存在的插件 -> 404
            ctx_404, sent_404 = self._make_fake_ctx(
                plugin_manager=FakePM(),
                path="/api/plugins/missing/actions/preview_demo",
            )
            await handle_plugin_routes(ctx_404)
            self.assertEqual(sent_404[0][0], 404)

    async def test_generic_plugin_action_route_redacts_secrets_on_error(self) -> None:
        from core.routes.plugins import handle_plugin_routes

        secret_key = "sk-leak-check-secret-7777"

        async def exploding_action(_action, _payload, _cfg, _ctx):
            raise RuntimeError(f"upstream failed with key {secret_key} and Bearer tok-xyz-888")

        class FakePlugin:
            id = "demo"
            source = "demo"
            plugin_dir = "."
            db_path = ""
            project_root = "."

            def load_raw_config(self):
                return {"llm": {"api_key": secret_key}}

            def load_config(self, *, resolve_global=True):
                return self.load_raw_config()

            def load_schema(self):
                return {
                    "pages": [
                        {
                            "id": "p",
                            "sections": [
                                {
                                    "id": "s",
                                    "fields": [
                                        {
                                            "key": "llm.api_key",
                                            "type": "secret_text",
                                            "mask_in_response": True,
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                }

            def get_library_path(self):
                return "."

            def get_hooks(self):
                return {"run_action": exploding_action}

        class FakePM:
            def get_plugin(self, _pid: str):
                return FakePlugin()

        ctx, sent = self._make_fake_ctx(
            plugin_manager=FakePM(),
            path="/api/plugins/demo/actions/preview_demo",
            body={"payload": {}},
        )
        await handle_plugin_routes(ctx)
        self.assertEqual(sent[0][0], 500)
        err_msg = sent[0][1]["error"]
        self.assertNotIn(secret_key, err_msg)
        self.assertNotIn("tok-xyz-888", err_msg)
        self.assertIn("[REDACTED]", err_msg)

    async def test_jmcomic_preview_author_dedup_hook_success_and_llm_error_fallback(self) -> None:
        from plugins.jmcomic.core_hooks import run_action

        class FakeSearchPage:
            def __init__(self, content):
                self.content = content
                self.page_count = 1
                self.is_single_album = False

        class FakeJmClient:
            def search_author(self, search_query: str, page: int = 1, **_kwargs):
                return FakeSearchPage(
                    [
                        ("700001", {"name": "[作者D] 夏日海边 [中文] [无修正]", "author": ["作者D"], "tags": ["中文"]}),
                        ("700002", {"name": "[作者D] 夏日海边 [日文]", "author": ["作者D"], "tags": ["日文"]}),
                        ("700003", {"name": "[作者D] 试看预告片", "author": ["作者D"], "tags": ["试看"]}),
                        ("700004", {"name": "[作者D] 旧作在线生肉版", "author": ["作者D"], "tags": ["日文"]}),
                        ("700005", {"name": "[其他作者] 误匹配作品", "author": ["其他作者"], "tags": []}),
                    ]
                )

        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "jmcomic.db")
            conn = sqlite3.connect(db_path)
            try:
                conn.executescript(
                    """
                    CREATE TABLE creators (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source TEXT NOT NULL,
                        handle TEXT NOT NULL,
                        external_id TEXT DEFAULT '',
                        display_name TEXT DEFAULT '',
                        folder_rel_path TEXT DEFAULT ''
                    );
                    CREATE TABLE works (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source TEXT NOT NULL,
                        creator_id INTEGER,
                        work_id TEXT NOT NULL,
                        title TEXT DEFAULT '',
                        author_handle TEXT DEFAULT '',
                        author_name TEXT DEFAULT '',
                        tags_json TEXT DEFAULT '[]',
                        cover_rel_path TEXT DEFAULT '',
                        media_count INTEGER DEFAULT 0,
                        extra_metadata_json TEXT DEFAULT '{}',
                        published_at TEXT DEFAULT '',
                        trashed_at INTEGER DEFAULT 0
                    );
                    """
                )
                conn.execute(
                    "INSERT INTO creators (source, handle, display_name) VALUES ('jmcomic', '作者D', '作者D')"
                )
                cid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                conn.execute(
                    """
                    INSERT INTO works (source, creator_id, work_id, title, author_handle, author_name, tags_json)
                    VALUES ('jmcomic', ?, '699999', '[作者D] 旧作 [中文] [无修正]', '作者D', '作者D', '["中文","无修正"]')
                    """,
                    (cid,),
                )
                conn.commit()
            finally:
                conn.close()

            cfg = {
                "crawler": {
                    "author_dedup_enabled": True,
                    "author_exact_match": True,
                    "author_dedup_llm_enabled": True,
                    "author_dedup_llm_custom_prompt": "跳过试看预告片",
                    "api_delay_min": 0.0,
                    "api_delay_max": 0.0,
                },
                "llm": {
                    "api_base": "https://api.example.com/v1",
                    "api_key": "sk-preview-secret-111",
                    "model": "preview-gpt",
                    "timeout_sec": 30,
                },
            }

            async def ok_llm(_messages: list[dict]) -> str:
                return json.dumps(
                    {
                        "drops": [
                            {
                                "dropped_id": "700003",
                                "kept_id": None,
                                "drop_type": "custom_exclusion",
                                "reason": "符合补充偏好：跳过试看预告片",
                            },
                            {
                                "dropped_id": "700004",
                                "kept_id": "699999",
                                "drop_type": "duplicate",
                                "reason": "本地库已有中文无修正版 #699999",
                            },
                        ]
                    },
                    ensure_ascii=False,
                )

            data = await run_action(
                "preview_author_dedup",
                {"target": "作者D"},
                cfg,
                {"db_path": db_path, "library_path": td, "project_root": td},
                client_factory=lambda _c: FakeJmClient(),
                llm_client=ok_llm,
            )
            self.assertEqual(data["llm_error"], "")
            self.assertEqual(data["summary"]["raw_count"], 5)
            self.assertEqual(data["summary"]["filtered_count"], 1)
            self.assertEqual(data["summary"]["rule_dropped_count"], 1)
            self.assertEqual(data["summary"]["llm_dropped_count"], 2)
            self.assertEqual(data["summary"]["custom_excluded_count"], 1)
            self.assertEqual(data["summary"]["local_ref_count"], 1)
            self.assertEqual(data["summary"]["kept_count"], 1)
            self.assertEqual([x["id"] for x in data["items"]["kept"]], ["700001"])
            local_hit = [x for x in data["items"]["llm_dropped"] if x["dropped_id"] == "700004"][0]
            self.assertTrue(local_hit["kept_is_local_only"])
            self.assertEqual(local_hit["kept_id"], "699999")

            # LLM 失败时返回明确 llm_error（脱敏）且保留规则初筛结果
            async def bad_llm(_messages: list[dict]) -> str:
                raise LlmDedupError("模型调用失败 key=sk-preview-secret-111")

            err_data = await run_action(
                "preview_author_dedup",
                {"target": "作者D"},
                cfg,
                {"db_path": db_path, "library_path": td, "project_root": td},
                client_factory=lambda _c: FakeJmClient(),
                llm_client=bad_llm,
            )
            self.assertIn("模型调用失败", err_data["llm_error"])
            self.assertNotIn("sk-preview-secret-111", err_data["llm_error"])
            self.assertEqual(err_data["summary"]["rule_dropped_count"], 1)
            self.assertEqual(err_data["summary"]["kept_count"], 3)

            # 空目标 -> ValueError；未知动作 -> KeyError
            with self.assertRaises(ValueError):
                await run_action("preview_author_dedup", {"target": "  "}, cfg, {})
            with self.assertRaises(KeyError):
                await run_action("unknown_act", {}, cfg, {})

    def test_jmcomic_config_schema_contains_phase4_sections_and_fields(self) -> None:
        schema_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "plugins",
            "jmcomic",
            "config_schema.json",
        )
        with open(schema_path, "r", encoding="utf-8") as f:
            schema = json.load(f)

        targets_page = next(p for p in schema["pages"] if p["id"] == "targets")
        sections = {s["id"]: s for s in targets_page["sections"]}

        dedup_fields = {fld["key"]: fld for fld in sections["author_dedup"]["fields"]}
        self.assertEqual(dedup_fields["crawler.author_dedup_rule_enabled"]["type"], "boolean")
        self.assertEqual(dedup_fields["crawler.author_dedup_llm_enabled"]["type"], "boolean")
        self.assertEqual(dedup_fields["crawler.author_dedup_llm_custom_prompt"]["type"], "textarea")
        self.assertNotIn("author_dedup_llm_model", sections)

        llm_page = next(p for p in schema["pages"] if p["id"] == "llm")
        self.assertEqual(llm_page["title"], "语言模型")
        llm_sections = {s["id"]: s for s in llm_page["sections"]}
        llm_fields = {fld["key"]: fld for fld in llm_sections["author_dedup_llm_model"]["fields"]}
        self.assertEqual(llm_fields["llm.api_base"]["global_key"], "llm.api_base")
        self.assertEqual(llm_fields["llm.api_key"]["mask_in_response"], True)
        self.assertEqual(llm_fields["llm.model"]["global_key"], "llm.model")
        self.assertEqual(llm_fields["llm.timeout_sec"]["global_key"], "llm.timeout_sec")
        self.assertEqual(llm_fields["llm.reasoning_effort"]["global_key"], "llm.reasoning_effort")
        self.assertEqual(llm_fields["llm.reasoning_effort"]["type"], "select")

        preview_sec = sections["author_dedup_preview"]
        self.assertEqual(preview_sec["type"], "action_preview")
        self.assertEqual(preview_sec["action"], "preview_author_dedup")
        self.assertEqual(preview_sec["save_action"], "save_author_dedup_cache")
        self.assertEqual(preview_sec["target_list_key"], "targets.authors")


class TestReasoningEffortAndPreviewCacheSave(unittest.IsolatedAsyncioTestCase):
    """全局推理强度映射、400/422 降级与预演保存缓存回归及故障注入用例。"""

    def test_global_and_core_reasoning_effort_mapping(self) -> None:
        from core.app_config import _normalize_plugins_global
        from core.llm.client import build_reasoning_payload_fields
        from core.plugin_sdk import apply_global_plugin_fallback

        norm_default = _normalize_plugins_global({})
        self.assertEqual(norm_default["llm"]["reasoning_effort"], "low")

        norm_invalid = _normalize_plugins_global({"llm": {"reasoning_effort": "bogus"}})
        self.assertEqual(norm_invalid["llm"]["reasoning_effort"], "low")

        norm_off = _normalize_plugins_global({"llm": {"reasoning_effort": "OFF"}})
        self.assertEqual(norm_off["llm"]["reasoning_effort"], "off")

        self.assertEqual(build_reasoning_payload_fields("off"), {"thinking": {"type": "disabled"}})
        self.assertEqual(
            build_reasoning_payload_fields("low"),
            {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
        )
        self.assertEqual(
            build_reasoning_payload_fields("high"),
            {"thinking": {"type": "enabled"}, "reasoning_effort": "high"},
        )
        self.assertEqual(
            build_reasoning_payload_fields("max"),
            {"thinking": {"type": "enabled"}, "reasoning_effort": "max"},
        )
        self.assertEqual(
            build_reasoning_payload_fields("default"),
            {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
        )
        self.assertEqual(
            build_reasoning_payload_fields("bogus"),
            {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
        )

        # jmcomic 本地配置与 payload 均移除 "default"：配置归一化回落 ""（跟随全局），payload 回落 "low"
        from plugins.jmcomic.config import normalize_jmcomic_config
        from plugins.jmcomic.llm_dedup import VALID_REASONING_EFFORTS as JM_VALID, _build_reasoning_payload_fields

        self.assertEqual(JM_VALID, ("off", "low", "medium", "high", "max"))
        self.assertEqual(
            _build_reasoning_payload_fields({"reasoning_effort": "default"}),
            {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
        )
        self.assertEqual(
            _build_reasoning_payload_fields({"reasoning_effort": ""}),
            {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
        )
        self.assertEqual(
            _build_reasoning_payload_fields({"reasoning_effort": "medium"}),
            {"thinking": {"type": "enabled"}, "reasoning_effort": "medium"},
        )
        self.assertEqual(
            normalize_jmcomic_config({"llm": {"reasoning_effort": "default"}})["llm"]["reasoning_effort"],
            "",
        )
        self.assertEqual(
            normalize_jmcomic_config({"llm": {"reasoning_effort": "medium"}})["llm"]["reasoning_effort"],
            "medium",
        )

        # 插件 llm.reasoning_effort 留空时继承全局，显式指定时保持覆盖
        inherited = apply_global_plugin_fallback(
            {"llm": {"reasoning_effort": ""}},
            global_cfg={"llm": {"reasoning_effort": "high"}},
        )
        self.assertEqual(inherited["llm"]["reasoning_effort"], "high")
        inherited_medium = apply_global_plugin_fallback(
            {"llm": {"reasoning_effort": ""}},
            global_cfg={"llm": {"reasoning_effort": "medium"}},
        )
        self.assertEqual(inherited_medium["llm"]["reasoning_effort"], "medium")
        inherited_default = apply_global_plugin_fallback(
            {"llm": {"reasoning_effort": ""}},
            global_cfg={"llm": {"reasoning_effort": "default"}},
        )
        self.assertEqual(inherited_default["llm"]["reasoning_effort"], "low")
        overridden = apply_global_plugin_fallback(
            {"llm": {"reasoning_effort": "off"}},
            global_cfg={"llm": {"reasoning_effort": "high"}},
        )
        self.assertEqual(overridden["llm"]["reasoning_effort"], "off")

    async def test_jmcomic_reasoning_payload_and_400_fallback(self) -> None:
        sent_payloads: list[dict] = []

        class FallbackAsyncClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, _url, *, headers=None, json=None, **_kwargs):
                sent_payloads.append(dict(json or {}))
                if len(sent_payloads) == 1:
                    # 模拟上游不支持 thinking/reasoning_effort 返回 400
                    return httpx.Response(400, json={"error": {"message": "unknown field: thinking"}})
                return httpx.Response(
                    200,
                    json={
                        "choices": [{"message": {"content": '{"drops": []}'}, "finish_reason": "stop"}],
                        "usage": {
                            "prompt_tokens": 1200,
                            "completion_tokens": 350,
                            "total_tokens": 1550,
                            "completion_tokens_details": {"reasoning_tokens": 210},
                        },
                    },
                )

        raw_items = [
            ("810001", {"name": "[作者E] 作品1 [中文]", "author": "作者E", "tags": ["中文"]}),
            ("810002", {"name": "[作者E] 作品2 [生肉]", "author": "作者E", "tags": ["日文"]}),
        ]
        cfg = {
            "llm": {
                "api_base": "http://127.0.0.1:11434/v1",
                "api_key": "",
                "model": "deepseek-flash",
                "reasoning_effort": "low",
            }
        }
        with mock.patch("plugins.jmcomic.llm_dedup.httpx.AsyncClient", FallbackAsyncClient):
            res = await run_author_dedup_pipeline(
                raw_items,
                target_author="作者E",
                policy=DedupPolicy(enabled=True, llm_enabled=True),
                cfg=cfg,
                bypass_cache=True,
            )
        self.assertTrue(res.llm_invoked)
        self.assertEqual(res.llm_attempts, 1)
        self.assertEqual(
            res.llm_usage,
            {
                "prompt_tokens": 1200,
                "completion_tokens": 350,
                "reasoning_tokens": 210,
                "total_tokens": 1550,
            },
        )
        self.assertEqual(len(sent_payloads), 2)
        self.assertEqual(sent_payloads[0].get("thinking"), {"type": "enabled"})
        self.assertEqual(sent_payloads[0].get("reasoning_effort"), "low")
        self.assertNotIn("thinking", sent_payloads[1])
        self.assertNotIn("reasoning_effort", sent_payloads[1])
        self.assertIn("response_format", sent_payloads[1])

    async def test_preview_save_cache_action_and_hit_across_reasoning_change(self) -> None:
        from plugins.jmcomic.core_hooks import run_action

        raw_items = [
            ("820001", {"name": "[作者F] 作品甲 完整版 [中文][無修正]", "author": "作者F", "tags": ["中文", "無修正"]}),
            ("820002", {"name": "[作者F] 作品甲 第一话 [生肉]", "author": "作者F", "tags": ["日文"]}),
        ]
        policy = DedupPolicy(enabled=True, llm_enabled=True)
        cfg_low = {
            "llm": {
                "api_base": "http://127.0.0.1:11434/v1",
                "api_key": "",
                "model": "deepseek-flash",
                "reasoning_effort": "low",
            }
        }
        cfg_high = {
            "llm": {
                "api_base": "http://127.0.0.1:11434/v1",
                "api_key": "",
                "model": "deepseek-flash",
                "reasoning_effort": "high",
            }
        }

        async def ok_llm(_messages: list[dict]) -> str:
            return json.dumps(
                {
                    "drops": [
                        {
                            "dropped_id": "820002",
                            "kept_id": "820001",
                            "drop_type": "duplicate",
                            "reason": "保留中文无修正版",
                        }
                    ]
                },
                ensure_ascii=False,
            )

        with tempfile.TemporaryDirectory() as td:
            cache_file = os.path.join(td, "llm_dedup_cache.json")
            # 1. 预演模式不写盘，但返回 cache_key 与 post_download_key
            preview_res = await run_author_dedup_pipeline(
                raw_items,
                target_author="作者F",
                policy=policy,
                cfg=cfg_low,
                bypass_cache=True,
                llm_client=ok_llm,
                cache_path=cache_file,
            )
            self.assertFalse(os.path.exists(cache_file))
            self.assertEqual(len(preview_res.cache_key), 64)

            # 2. 通过 save_author_dedup_cache 动作写入缓存
            save_ret = await run_action(
                "save_author_dedup_cache",
                {
                    "cache_payload": {
                        "cache_key": preview_res.cache_key,
                        "post_download_key": preview_res.post_download_key,
                        "author": "作者F",
                        "model": "deepseek-flash",
                        "drops": preview_res.llm_dropped,
                    }
                },
                cfg_low,
                {"cache_path": cache_file},
            )
            self.assertTrue(save_ret["saved"])
            self.assertTrue(os.path.isfile(cache_file))

            # 3. 切换推理强度后正式抓取，仍应 0 消耗命中已保存缓存
            async def should_not_invoke(_messages: list[dict]) -> str:
                raise AssertionError("缓存命中时不应再次调用 LLM")

            hit_res = await run_author_dedup_pipeline(
                raw_items,
                target_author="作者F",
                policy=policy,
                cfg=cfg_high,
                bypass_cache=False,
                llm_client=should_not_invoke,
                cache_path=cache_file,
            )
            self.assertTrue(hit_res.cache_hit)
            self.assertEqual([aid for aid, _ in hit_res.selected], ["820001"])

            # 4. 故障注入：非法 cache_key / 缺失 kept_id 必须拒绝落盘
            with self.assertRaises(ValueError):
                await run_action(
                    "save_author_dedup_cache",
                    {"cache_payload": {"cache_key": "bad-key", "author": "作者F", "drops": []}},
                    cfg_low,
                    {"cache_path": cache_file},
                )
            with self.assertRaises(ValueError):
                await run_action(
                    "save_author_dedup_cache",
                    {
                        "cache_payload": {
                            "cache_key": preview_res.cache_key,
                            "author": "作者F",
                            "drops": [{"dropped_id": "820002", "drop_type": "duplicate", "kept_id": None}],
                        }
                    },
                    cfg_low,
                    {"cache_path": cache_file},
                )

    async def test_rule_dedup_disabled_llm_only_preserves_exact_author_match(self) -> None:
        from plugins.jmcomic.dedup import DedupPolicy
        from plugins.jmcomic.llm_dedup import build_llm_dedup_cache_key, run_author_dedup_pipeline

        raw_items = [
            ("910001", {"name": "[山櫻漢化] [作者G] 同一本", "author": "作者G"}),
            ("910002", {"name": "[無修正] [作者G] 同一本", "author": "作者G", "tags": ["中文"]}),
            ("910003", {"name": "[其他作者] 同一本", "author": "其他作者"}),
        ]

        seen_payloads: list[dict] = []

        async def _fake_llm(messages: list[dict]) -> str:
            seen_payloads.append(json.loads(messages[-1]["content"]))
            return json.dumps(
                {
                    "drops": [
                        {
                            "dropped_id": "910001",
                            "kept_id": "910002",
                            "drop_type": "duplicate",
                            "reason": "保留中文无修版本",
                        }
                    ]
                },
                ensure_ascii=False,
            )

        with tempfile.TemporaryDirectory() as td:
            cache_file = os.path.join(td, "llm_cache.json")
            policy_llm_only = DedupPolicy.from_config(
                {
                    "crawler": {
                        "author_dedup_enabled": True,
                        "author_dedup_rule_enabled": False,
                        "author_dedup_llm_enabled": True,
                        "author_exact_match": True,
                    }
                }
            )
            res = await run_author_dedup_pipeline(
                raw_items,
                target_author="作者G",
                policy=policy_llm_only,
                cfg={"llm": {"model": "test-model"}},
                bypass_cache=True,
                llm_client=_fake_llm,
                cache_path=cache_file,
            )
            # 1. 严格作者匹配仍生效（过滤 910003）；规则丢弃为空；两部候选全量交由 LLM 裁决
            self.assertEqual(res.filtered_by_author, 1)
            self.assertEqual(res.rule_dropped, [])
            self.assertTrue(res.llm_invoked)
            self.assertEqual(len(seen_payloads), 1)
            self.assertEqual(sorted(it["id"] for it in seen_payloads[0]["online_candidates"]), ["910001", "910002"])
            self.assertEqual([aid for aid, _ in res.selected], ["910002"])

            # 2. 规则与 LLM 均关闭时保留全部作者匹配项且不报错
            policy_both_off = DedupPolicy.from_config(
                {
                    "crawler": {
                        "author_dedup_enabled": True,
                        "author_dedup_rule_enabled": False,
                        "author_dedup_llm_enabled": False,
                        "author_exact_match": True,
                    }
                }
            )
            res_off = await run_author_dedup_pipeline(
                raw_items,
                target_author="作者G",
                policy=policy_both_off,
                cfg={},
                bypass_cache=True,
                cache_path=cache_file,
            )
            self.assertEqual(res_off.filtered_by_author, 1)
            self.assertEqual(res_off.rule_dropped, [])
            self.assertEqual(res_off.llm_dropped, [])
            self.assertEqual([aid for aid, _ in res_off.selected], ["910001", "910002"])

            # 3. rule_enabled 变化使缓存键不同
            k_rule_on = build_llm_dedup_cache_key(
                target_author="作者G",
                online_items=[{"id": "910001", "title": "t", "tags": [], "owned": False}],
                local_references=[],
                policy=DedupPolicy(rule_enabled=True),
                model="test-model",
            )
            k_rule_off = build_llm_dedup_cache_key(
                target_author="作者G",
                online_items=[{"id": "910001", "title": "t", "tags": [], "owned": False}],
                local_references=[],
                policy=DedupPolicy(rule_enabled=False),
                model="test-model",
            )
            self.assertNotEqual(k_rule_on, k_rule_off)


if __name__ == "__main__":
    unittest.main()
