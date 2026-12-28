"""跨图集多话系列 Core 共享 LLM 客户端、粗分桶器、防误合校验与异步任务调度离线单测与故障注入。"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from typing import Any

import httpx

from core.db.database import MediaDatabase
from core.llm import (
    AsyncLlmClient,
    LlmAuthError,
    LlmConfig,
    LlmConfigError,
    LlmContentFilterError,
    LlmRateLimitError,
    LlmTransientError,
    extract_json_payload,
    is_loopback_url,
    redact_llm_secrets,
    resolve_llm_config,
)
from core.series import (
    BucketValidationError,
    CandidateBucket,
    ExistingSeriesSummary,
    SeriesAutoLinkConflictError,
    SeriesAutoLinkJobManager,
    WorkTextProfile,
    build_candidate_buckets,
    build_work_text_profile,
    link_bucket,
    normalize_series_title_core,
    validate_linker_output,
)


def _seed_creator(db: MediaDatabase, source: str, handle: str) -> int:
    with db._write_lock:
        conn = db._get_conn()
        cur = conn.execute(
            """
            INSERT INTO creators (source, handle, display_name, folder_rel_path, updated_at)
            VALUES (?, ?, ?, ?, 1000)
            """,
            (source, handle, handle, f"{source}/{handle}"),
        )
        conn.commit()
        return int(cur.lastrowid)


def _seed_work(
    db: MediaDatabase,
    *,
    source: str,
    creator_id: int,
    work_id: str,
    title: str,
    tags: list[str] | None = None,
    extra: dict[str, Any] | None = None,
    published_at: int = 1000,
    media_count: int = 24,
) -> int:
    with db._write_lock:
        conn = db._get_conn()
        cur = conn.execute(
            """
            INSERT INTO works (
                source, work_id, creator_id, title, media_count, published_at,
                tags_json, extra_metadata_json, trashed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                source,
                work_id,
                creator_id,
                title,
                media_count,
                published_at,
                json.dumps(tags or [], ensure_ascii=False),
                json.dumps(extra or {}, ensure_ascii=False),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def _ok_chat_json(content: str, *, model: str = "test-model") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-test",
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": content},
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 40},
        },
    )


class TestCoreLlmClient(unittest.IsolatedAsyncioTestCase):
    """测试 Core 共享 LLM 客户端：回环直连、协议降级、思考块抽取、故障注入与密钥脱敏。"""

    def test_loopback_and_config_validation(self) -> None:
        self.assertTrue(is_loopback_url("http://127.0.0.1:11434/v1"))
        self.assertTrue(is_loopback_url("http://localhost:1234/v1"))
        self.assertTrue(is_loopback_url("http://[::1]:8000/v1"))
        self.assertFalse(is_loopback_url("https://api.openai.com/v1"))

        # 回环地址允许空 api_key
        local_cfg = resolve_llm_config(
            {"api_base": "http://127.0.0.1:11434/v1", "api_key": "", "model": "qwen2.5:14b"},
            settings={"plugins_global": {"llm": {}}},
        )
        self.assertTrue(local_cfg.is_loopback)
        self.assertEqual(local_cfg.api_key, "")

        # 远程地址缺 api_key 必须报错
        with self.assertRaises(LlmConfigError):
            resolve_llm_config(
                {"api_base": "https://api.example.com/v1", "api_key": "", "model": "gpt-4o-mini"},
                settings={"plugins_global": {"llm": {}}},
            )

        # 回环客户端必须强制 trust_env=False 绕过系统代理
        local_client = AsyncLlmClient(local_cfg)
        http_client = local_client._build_http_client(read_timeout=20.0)
        try:
            self.assertFalse(http_client._trust_env)
        finally:
            asyncio.run(http_client.aclose())

    def test_think_block_and_fence_json_extraction(self) -> None:
        raw = (
            "<think>\n先分析标题关系：第1话与第2话属于同一部作品。\n</think>\n"
            "```json\n"
            '{"new_series": [{"title": "星海旅人", "work_ids": [1, 2]}], "append_to_series": []}\n'
            "```"
        )
        parsed = extract_json_payload(raw)
        self.assertEqual(parsed["new_series"][0]["title"], "星海旅人")
        self.assertEqual(parsed["new_series"][0]["work_ids"], [1, 2])

    async def test_http_400_response_format_fallback(self) -> None:
        seen_payloads: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_payloads.append(body)
            if "response_format" in body:
                return httpx.Response(
                    400,
                    json={"error": {"message": "response_format is not supported by this model"}},
                )
            return _ok_chat_json('{"new_series": [], "append_to_series": []}')

        cfg = LlmConfig(api_base="http://127.0.0.1:11434/v1", api_key="", model="local-llm", max_retries=0)
        async with AsyncLlmClient(cfg, transport=httpx.MockTransport(handler)) as client:
            resp = await client.chat_completion([{"role": "user", "content": "hi"}], json_mode=True)

        self.assertEqual(len(seen_payloads), 2)
        self.assertIn("response_format", seen_payloads[0])
        self.assertNotIn("response_format", seen_payloads[1])
        self.assertTrue(resp.retried_without_response_format)
        self.assertEqual(resp.parsed_json, {"new_series": [], "append_to_series": []})

    async def test_fault_injection_timeouts_rate_limit_5xx_and_secret_redaction(self) -> None:
        secret_key = "sk-super-secret-phanesdb-token-99887766"

        # 1. ConnectTimeout -> LlmTransientError 且不含密钥
        def connect_timeout_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout(f"connect failed with Bearer {secret_key}", request=request)

        cfg = LlmConfig(
            api_base="https://api.example.com/v1",
            api_key=secret_key,
            model="gpt-4o-mini",
            max_retries=0,
        )
        async with AsyncLlmClient(cfg, transport=httpx.MockTransport(connect_timeout_handler)) as client:
            with self.assertRaises(LlmTransientError) as ctx:
                await client.chat_completion([{"role": "user", "content": "hi"}])
        self.assertNotIn(secret_key, str(ctx.exception))
        self.assertIn("[REDACTED]", str(ctx.exception))

        # 2. ReadTimeout -> LlmTransientError
        def read_timeout_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("read timed out", request=request)

        async with AsyncLlmClient(cfg, transport=httpx.MockTransport(read_timeout_handler)) as client:
            with self.assertRaises(LlmTransientError) as ctx2:
                await client.chat_completion([{"role": "user", "content": "hi"}])
        self.assertEqual(ctx2.exception.error_code, "read_timeout")

        # 3. HTTP 429 超限 -> LlmRateLimitError 且脱敏
        calls_429 = 0

        def rate_limit_handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls_429
            calls_429 += 1
            return httpx.Response(
                429,
                headers={"Retry-After": "0.01"},
                json={"error": {"message": f"rate limit for api_key={secret_key}"}},
            )

        cfg_retry = LlmConfig(
            api_base="https://api.example.com/v1",
            api_key=secret_key,
            model="gpt-4o-mini",
            max_retries=1,
        )
        async with AsyncLlmClient(cfg_retry, transport=httpx.MockTransport(rate_limit_handler)) as client:
            with self.assertRaises(LlmRateLimitError) as ctx3:
                await client.chat_completion([{"role": "user", "content": "hi"}])
        self.assertEqual(calls_429, 2)
        self.assertNotIn(secret_key, str(ctx3.exception))

        # 4. HTTP 502 先失败后恢复
        calls_502 = 0

        def flaky_502_handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls_502
            calls_502 += 1
            if calls_502 == 1:
                return httpx.Response(502, text="bad gateway")
            return _ok_chat_json('{"ok": true}')

        async with AsyncLlmClient(cfg_retry, transport=httpx.MockTransport(flaky_502_handler)) as client:
            resp = await client.chat_completion([{"role": "user", "content": "hi"}])
        self.assertEqual(calls_502, 2)
        self.assertEqual(resp.parsed_json, {"ok": True})

        # 5. HTTP 401 不重试直接抛 LlmAuthError 且脱敏
        calls_401 = 0

        def auth_fail_handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls_401
            calls_401 += 1
            return httpx.Response(
                401,
                json={"error": {"message": f"Invalid key {secret_key}"}},
            )

        async with AsyncLlmClient(cfg_retry, transport=httpx.MockTransport(auth_fail_handler)) as client:
            with self.assertRaises(LlmAuthError) as ctx4:
                await client.chat_completion([{"role": "user", "content": "hi"}])
        self.assertEqual(calls_401, 1)
        self.assertNotIn(secret_key, str(ctx4.exception))

        # 6. content_filter 不可重试
        def cf_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "content_filter", "message": {"content": ""}}]},
            )

        async with AsyncLlmClient(cfg_retry, transport=httpx.MockTransport(cf_handler)) as client:
            with self.assertRaises(LlmContentFilterError):
                await client.chat_completion([{"role": "user", "content": "hi"}])

        self.assertNotIn(secret_key, redact_llm_secrets(f"Bearer {secret_key}", secrets=[secret_key]))


class TestSeriesBucketer(unittest.TestCase):
    """测试确定性粗分桶器：标题去噪、孤立跳过、增量未锁定注入与超大桶切分。"""

    def test_title_normalization_and_bucketing(self) -> None:
        self.assertEqual(
            normalize_series_title_core("[汉化组] 魔法学园日常 第1话 (C104)"),
            normalize_series_title_core("[某社团] 魔法学园日常 第2话 [DL版]"),
        )
        self.assertEqual(
            normalize_series_title_core("深海物语 前篇"),
            normalize_series_title_core("深海物语 后篇"),
        )

        works = [
            build_work_text_profile(
                {"id": 1, "title": "[汉化] 魔法学园 第1话", "tags_json": '["artist:alice"]', "published_at": 100}
            ),
            build_work_text_profile(
                {"id": 2, "title": "[汉化] 魔法学园 第2话", "tags_json": '["artist:alice"]', "published_at": 200}
            ),
            # 孤立单本（不同作者、不同标题）应被跳过（0 Token）
            build_work_text_profile(
                {"id": 3, "title": "完全独立的单篇故事", "tags_json": '["artist:solo_bob"]', "published_at": 300}
            ),
            # 靠标题相似聚拢（无作者标签）
            build_work_text_profile({"id": 4, "title": "红月奇谭 上卷", "published_at": 400}),
            build_work_text_profile({"id": 5, "title": "红月奇谭 下卷", "published_at": 500}),
        ]
        res = build_candidate_buckets(works)
        self.assertEqual(res.skipped_isolated_work_ids, (3,))
        self.assertEqual(len(res.buckets), 2)
        bucket_id_sets = [set(w.work_id for w in b.works) for b in res.buckets]
        self.assertIn({1, 2}, bucket_id_sets)
        self.assertIn({4, 5}, bucket_id_sets)

    def test_oversized_bucket_split_under_cap(self) -> None:
        # 80 本同画师图集，应按标题前缀切分为 <= 35 本的子桶
        works = [
            build_work_text_profile(
                {
                    "id": idx + 1,
                    "title": f"系列{chr(65 + (idx // 8))} 第{(idx % 8) + 1}话",
                    "tags_json": '["artist:prolific_author"]',
                    "published_at": 1000 + idx,
                }
            )
            for idx in range(80)
        ]
        res = build_candidate_buckets(works, max_bucket_size=35)
        self.assertGreaterEqual(len(res.buckets), 3)
        total_in_buckets = 0
        for b in res.buckets:
            self.assertLessEqual(len(b.works), 35)
            total_in_buckets += len(b.works)
        self.assertEqual(total_in_buckets + len(res.skipped_isolated_work_ids), 80)


class TestSeriesLlmLinkerValidation(unittest.IsolatedAsyncioTestCase):
    """测试 LLM 关联防误合校验器：幻觉 ID、重复 ID、负样本黑名单、人工锁定与纠错重试。"""

    def _make_bucket(self) -> tuple[CandidateBucket, dict[int, ExistingSeriesSummary]]:
        w1 = WorkTextProfile(work_id=10, title="星尘物语 第1话", normalized_core="星尘物语")
        w2 = WorkTextProfile(work_id=11, title="星尘物语 第2话", normalized_core="星尘物语")
        w3 = WorkTextProfile(work_id=12, title="星尘物语 第3话", normalized_core="星尘物语")
        unlocked = ExistingSeriesSummary(
            series_id=50,
            title="旧系列",
            is_locked=False,
            work_ids=(1, 2),
            member_samples=("旧系列 第1话", "旧系列 第2话"),
            normalized_core="旧系列",
        )
        locked = ExistingSeriesSummary(
            series_id=99,
            title="人工锁定系列",
            is_locked=True,
            work_ids=(3, 4),
            member_samples=("人工锁定 第1话",),
            normalized_core="人工锁定",
        )
        bucket = CandidateBucket(
            bucket_index=0,
            reason="title:星尘物语",
            works=(w1, w2, w3),
            existing_series=(unlocked,),
        )
        return bucket, {50: unlocked, 99: locked}

    def test_validator_rejects_hallucination_duplicate_exclusion_and_locked(self) -> None:
        _, series_map = self._make_bucket()
        allowed = {10, 11, 12}

        # 幻觉 ID
        with self.assertRaises(BucketValidationError):
            validate_linker_output(
                {"new_series": [{"title": "星尘物语", "work_ids": [10, 9999]}]},
                allowed_work_ids=allowed,
                existing_series_by_id=series_map,
            )

        # 跨组重复 ID
        with self.assertRaises(BucketValidationError):
            validate_linker_output(
                {
                    "new_series": [
                        {"title": "组A", "work_ids": [10, 11]},
                        {"title": "组B", "work_ids": [11, 12]},
                    ]
                },
                allowed_work_ids=allowed,
                existing_series_by_id=series_map,
            )

        # 命中负样本对 (10, 11)
        with self.assertRaises(BucketValidationError):
            validate_linker_output(
                {"new_series": [{"title": "星尘物语", "work_ids": [10, 11]}]},
                allowed_work_ids=allowed,
                existing_series_by_id=series_map,
                excluded_pairs={(10, 11)},
            )

        # 试图修改人工锁定系列 series_id=99
        with self.assertRaises(BucketValidationError):
            validate_linker_output(
                {
                    "new_series": [],
                    "append_to_series": [
                        {"series_id": 99, "work_ids": [12], "ordered_work_ids": [3, 4, 12]}
                    ],
                },
                allowed_work_ids=allowed,
                existing_series_by_id=series_map,
            )

    async def test_linker_retries_once_and_recovers_or_skips(self) -> None:
        bucket, series_map = self._make_bucket()
        call_count = 0

        # 第 1 次返回幻觉 ID + 思考块，第 2 次收到纠错反馈后返回合法 JSON
        def recover_handler(request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _ok_chat_json('<think>err</think>{"new_series": [{"title": "星尘物语", "work_ids": [10, 888]}]}')
            return _ok_chat_json('{"new_series": [{"title": "星尘物语", "work_ids": [10, 11, 12]}], "append_to_series": []}')

        cfg = LlmConfig(api_base="http://127.0.0.1:11434/v1", api_key="", model="local-llm", max_retries=0)
        async with AsyncLlmClient(cfg, transport=httpx.MockTransport(recover_handler)) as client:
            res = await link_bucket(client, bucket, all_existing_series_by_id=series_map)

        self.assertTrue(res.ok)
        self.assertEqual(res.retries_used, 1)
        self.assertEqual(call_count, 2)
        self.assertEqual(res.plan.new_series[0].work_ids, (10, 11, 12))

        # 两次均违背负样本 -> 跳过该桶但不崩溃
        bad_calls = 0

        def always_bad_handler(request: httpx.Request) -> httpx.Response:
            nonlocal bad_calls
            bad_calls += 1
            return _ok_chat_json('{"new_series": [{"title": "违规组", "work_ids": [10, 11]}]}')

        async with AsyncLlmClient(cfg, transport=httpx.MockTransport(always_bad_handler)) as client:
            res2 = await link_bucket(
                client,
                bucket,
                excluded_pairs={(10, 11)},
                all_existing_series_by_id=series_map,
            )
        self.assertFalse(res2.ok)
        self.assertTrue(res2.skipped)
        self.assertEqual(bad_calls, 2)
        self.assertIn("负样本", res2.error)


class TestSeriesAutoLinkJobManager(unittest.IsolatedAsyncioTestCase):
    """测试异步任务管理器：端到端落库、互斥冲突、全量保锁、取消保留已完成桶与致命报错脱敏。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "media.db")
        self.db = MediaDatabase(self.db_path)
        self.creator_id = _seed_creator(self.db, "album_src", "fav_folder")

    def tearDown(self) -> None:
        self.db.close_all()
        self._tmp.cleanup()

    async def test_incremental_append_and_full_mode_preserves_locked(self) -> None:
        w1 = _seed_work(
            self.db,
            source="album_src",
            creator_id=self.creator_id,
            work_id="w1",
            title="樱花恋曲 第1话",
            tags=["artist:hana"],
            published_at=100,
        )
        w2 = _seed_work(
            self.db,
            source="album_src",
            creator_id=self.creator_id,
            work_id="w2",
            title="樱花恋曲 第2话",
            tags=["artist:hana"],
            published_at=200,
        )
        w3 = _seed_work(
            self.db,
            source="album_src",
            creator_id=self.creator_id,
            work_id="w3",
            title="人工锁定番外 第1话",
            tags=["artist:manual_author"],
            published_at=300,
        )
        w4 = _seed_work(
            self.db,
            source="album_src",
            creator_id=self.creator_id,
            work_id="w4",
            title="人工锁定番外 第2话",
            tags=["artist:manual_author"],
            published_at=400,
        )
        # 人工建组（自动 is_locked=1）
        locked_series = self.db.create_series(
            source="album_src",
            creator_id=self.creator_id,
            work_ids=[w3, w4],
            title="人工锁定番外",
            origin="manual",
        )

        events: list[dict[str, Any]] = []

        def handler_step1(request: httpx.Request) -> httpx.Response:
            return _ok_chat_json(
                json.dumps(
                    {"new_series": [{"title": "樱花恋曲", "work_ids": [w1, w2]}], "append_to_series": []},
                    ensure_ascii=False,
                )
            )

        cfg = LlmConfig(api_base="http://127.0.0.1:11434/v1", api_key="", model="local-llm", max_retries=0)
        mgr = SeriesAutoLinkJobManager(
            db_provider=lambda _src: self.db,
            broadcast_cb=events.append,
            transport=httpx.MockTransport(handler_step1),
        )
        snap = await mgr.start_job(
            source="album_src",
            creator_id=self.creator_id,
            mode="incremental",
            llm_config=cfg,
        )
        done = await mgr.wait_job(snap["job_id"])
        assert done is not None
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["created_series_count"], 1)
        self.assertEqual(done["linked_works_count"], 2)

        series_list = self.db.list_folder_series_summary(self.creator_id)
        self.assertEqual(len(series_list), 2)
        llm_series = [s for s in series_list if s["origin"] == "llm"][0]
        self.assertEqual(llm_series["work_ids"], [w1, w2])
        self.assertEqual(llm_series["is_locked"], 0)

        # 新入库第 3 话 -> 增量模式追加到未锁定系列
        w5 = _seed_work(
            self.db,
            source="album_src",
            creator_id=self.creator_id,
            work_id="w5",
            title="樱花恋曲 第3话",
            tags=["artist:hana"],
            published_at=500,
        )

        def handler_step2(request: httpx.Request) -> httpx.Response:
            return _ok_chat_json(
                json.dumps(
                    {
                        "new_series": [],
                        "append_to_series": [
                            {
                                "series_id": llm_series["id"],
                                "work_ids": [w5],
                                "ordered_work_ids": [w1, w2, w5],
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
            )

        mgr2 = SeriesAutoLinkJobManager(
            db_provider=lambda _src: self.db,
            broadcast_cb=events.append,
            transport=httpx.MockTransport(handler_step2),
        )
        snap2 = await mgr2.start_job(
            source="album_src",
            creator_id=self.creator_id,
            mode="incremental",
            llm_config=cfg,
        )
        done2 = await mgr2.wait_job(snap2["job_id"])
        assert done2 is not None
        self.assertEqual(done2["updated_series_count"], 1)
        refreshed = [s for s in self.db.list_folder_series_summary(self.creator_id) if s["id"] == llm_series["id"]][0]
        self.assertEqual(refreshed["work_ids"], [w1, w2, w5])

        # 全量模式：仅重算未锁定系列，严格保留人工锁定系列且不写入负样本表
        def handler_full(request: httpx.Request) -> httpx.Response:
            return _ok_chat_json(
                json.dumps(
                    {"new_series": [{"title": "樱花恋曲 全集", "work_ids": [w1, w2, w5]}]},
                    ensure_ascii=False,
                )
            )

        mgr3 = SeriesAutoLinkJobManager(
            db_provider=lambda _src: self.db,
            broadcast_cb=events.append,
            transport=httpx.MockTransport(handler_full),
        )
        snap3 = await mgr3.start_job(
            source="album_src",
            creator_id=self.creator_id,
            mode="full",
            llm_config=cfg,
        )
        done3 = await mgr3.wait_job(snap3["job_id"])
        assert done3 is not None
        self.assertEqual(done3["status"], "completed")
        after_full = self.db.list_folder_series_summary(self.creator_id)
        self.assertEqual(len(after_full), 2)
        locked_after = [s for s in after_full if s["id"] == locked_series["id"]]
        self.assertEqual(len(locked_after), 1)
        self.assertEqual(locked_after[0]["work_ids"], [w3, w4])
        # 全量重算绝不污染负样本表
        self.assertEqual(self.db.list_folder_exclusions(self.creator_id), set())

    async def test_conflict_cancel_preserves_committed_bucket_and_auth_redaction(self) -> None:
        # 构造 2 个独立桶：桶 A 立刻返回落库，桶 B 阻塞等待取消
        a1 = _seed_work(
            self.db, source="album_src", creator_id=self.creator_id,
            work_id="a1", title="烈火战记 第1话", tags=["artist:author_a"], published_at=100,
        )
        a2 = _seed_work(
            self.db, source="album_src", creator_id=self.creator_id,
            work_id="a2", title="烈火战记 第2话", tags=["artist:author_a"], published_at=200,
        )
        b1 = _seed_work(
            self.db, source="album_src", creator_id=self.creator_id,
            work_id="b1", title="冰霜传说 第1话", tags=["artist:author_b"], published_at=300,
        )
        b2 = _seed_work(
            self.db, source="album_src", creator_id=self.creator_id,
            work_id="b2", title="冰霜传说 第2话", tags=["artist:author_b"], published_at=400,
        )

        bucket_a_committed = asyncio.Event()
        bucket_b_entered = asyncio.Event()
        events: list[dict[str, Any]] = []

        async def slow_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            user_msg = body["messages"][1]["content"]
            if "烈火战记" in user_msg:
                return _ok_chat_json(
                    json.dumps({"new_series": [{"title": "烈火战记", "work_ids": [a1, a2]}]}, ensure_ascii=False)
                )
            bucket_b_entered.set()
            await asyncio.sleep(30.0)
            return _ok_chat_json(
                json.dumps({"new_series": [{"title": "冰霜传说", "work_ids": [b1, b2]}]}, ensure_ascii=False)
            )

        def on_event(ev: dict[str, Any]) -> None:
            events.append(ev)
            if ev.get("type") == "series_autolink_progress" and ev["data"].get("created_series_count", 0) >= 1:
                bucket_a_committed.set()

        cfg = LlmConfig(api_base="http://127.0.0.1:11434/v1", api_key="", model="local-llm", max_retries=0)
        mgr = SeriesAutoLinkJobManager(
            db_provider=lambda _src: self.db,
            broadcast_cb=on_event,
            bucket_concurrency=2,
            transport=httpx.MockTransport(slow_handler),
        )
        started = await mgr.start_job(
            source="album_src",
            creator_id=self.creator_id,
            mode="incremental",
            llm_config=cfg,
        )

        # 同文件夹并发重复触发必须抛出互斥冲突并携带在途 job_id
        with self.assertRaises(SeriesAutoLinkConflictError) as conflict_ctx:
            await mgr.start_job(
                source="album_src",
                creator_id=self.creator_id,
                mode="incremental",
                llm_config=cfg,
            )
        self.assertEqual(conflict_ctx.exception.active_job_id, started["job_id"])

        await asyncio.wait_for(bucket_a_committed.wait(), timeout=5.0)
        await asyncio.wait_for(bucket_b_entered.wait(), timeout=5.0)
        await mgr.cancel_job(started["job_id"])
        final = await asyncio.wait_for(mgr.wait_job(started["job_id"]), timeout=5.0)
        assert final is not None
        self.assertEqual(final["status"], "cancelled")
        # 已原子落库的桶 A 必须完整保留，未完成的桶 B 不得落库
        saved = self.db.list_folder_series_summary(self.creator_id)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["title"], "烈火战记")
        self.assertEqual(saved[0]["work_ids"], [a1, a2])
        event_types = [e["type"] for e in events]
        self.assertIn("series_autolink_done", event_types)
        self.assertIn("series_updated", event_types)

        # 致命鉴权错误（401）测试：WS 广播与任务错误绝不含 api_key
        secret_key = "sk-never-leak-to-ws-1234567890"
        ws_events: list[dict[str, Any]] = []

        def auth_401_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                json={"error": {"message": f"invalid bearer {secret_key}"}},
            )

        mgr_auth = SeriesAutoLinkJobManager(
            db_provider=lambda _src: self.db,
            broadcast_cb=ws_events.append,
            transport=httpx.MockTransport(auth_401_handler),
        )
        remote_cfg = LlmConfig(
            api_base="https://api.example.com/v1",
            api_key=secret_key,
            model="gpt-4o-mini",
            max_retries=0,
        )
        auth_job = await mgr_auth.start_job(
            source="album_src",
            creator_id=self.creator_id,
            mode="incremental",
            llm_config=remote_cfg,
        )
        auth_done = await asyncio.wait_for(mgr_auth.wait_job(auth_job["job_id"]), timeout=5.0)
        assert auth_done is not None
        self.assertEqual(auth_done["status"], "failed")
        self.assertNotIn(secret_key, auth_done["error"])
        self.assertNotIn(secret_key, json.dumps(ws_events, ensure_ascii=False))

    async def test_cross_bucket_unlocked_series_id_rejected_and_prepare_mutex(self) -> None:
        # 1) 跨桶未锁定 series_id 幻觉不得通过校验
        w1 = _seed_work(self.db, source="album_src", creator_id=self.creator_id, work_id="cb_1", title="[Alpha] 冒险物语 第1话", published_at=100)
        w2 = _seed_work(self.db, source="album_src", creator_id=self.creator_id, work_id="cb_2", title="[Alpha] 冒险物语 第2话", published_at=200)
        other_series = ExistingSeriesSummary(
            series_id=999,
            title="其他桶未锁定系列",
            is_locked=False,
            work_ids=(801, 802),
        )
        bucket = CandidateBucket(
            bucket_index=0,
            reason="test",
            works=(
                WorkTextProfile(work_id=w1, title="[Alpha] 冒险物语 第1话"),
                WorkTextProfile(work_id=w2, title="[Alpha] 冒险物语 第2话"),
            ),
            existing_series=(),
        )

        def _ok_resp(payload: dict[str, Any]) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]},
            )

        def hallucinate_other_bucket(_request: httpx.Request) -> httpx.Response:
            return _ok_resp(
                {
                    "new_series": [],
                    "append_to_series": [{"series_id": 999, "work_ids": [w1, w2]}],
                }
            )

        cfg = LlmConfig(api_base="http://127.0.0.1:11434/v1", api_key="", model="qwen2.5:14b", max_retries=0)
        async with AsyncLlmClient(cfg, transport=httpx.MockTransport(hallucinate_other_bucket)) as client:
            res = await link_bucket(
                client,
                bucket,
                all_existing_series_by_id={999: other_series},
            )
        self.assertFalse(res.ok)
        self.assertTrue(res.skipped)
        self.assertIn("999", res.error)

        # 2) _prepare_buckets 异步阻塞窗口内同文件夹并发 start_job 必须立刻触发 409 互斥
        import threading

        entered = threading.Event()
        release = threading.Event()
        mgr = SeriesAutoLinkJobManager(
            db_provider=lambda _src: self.db,
            transport=httpx.MockTransport(lambda _req: _ok_resp({"new_series": [], "append_to_series": []})),
        )
        orig_prepare = mgr._prepare_buckets

        def slow_prepare(*args: Any, **kwargs: Any) -> Any:
            entered.set()
            release.wait(timeout=5.0)
            return orig_prepare(*args, **kwargs)

        mgr._prepare_buckets = slow_prepare  # type: ignore[method-assign]
        t1 = asyncio.create_task(
            mgr.start_job(source="album_src", creator_id=self.creator_id, mode="incremental", llm_config=cfg)
        )
        await asyncio.to_thread(entered.wait, 5.0)
        with self.assertRaises(SeriesAutoLinkConflictError):
            await mgr.start_job(source="album_src", creator_id=self.creator_id, mode="incremental", llm_config=cfg)
        release.set()
        job1 = await t1
        await asyncio.wait_for(mgr.wait_job(job1["job_id"]), timeout=5.0)

    async def test_retry_alternates_assistant_role_and_strips_raw_exc_cause(self) -> None:
        # 1) 验证重试时对话消息严格交替 system -> user -> assistant -> user（避免连续两个 user 导致 400）
        w1 = _seed_work(self.db, source="album_src", creator_id=self.creator_id, work_id="alt_1", title="[Beta] 连载 第1话", published_at=100)
        w2 = _seed_work(self.db, source="album_src", creator_id=self.creator_id, work_id="alt_2", title="[Beta] 连载 第2话", published_at=200)
        bucket = CandidateBucket(
            bucket_index=0,
            reason="test",
            works=(
                WorkTextProfile(work_id=w1, title="[Beta] 连载 第1话"),
                WorkTextProfile(work_id=w2, title="[Beta] 连载 第2话"),
            ),
            existing_series=(),
        )
        seen_roles: list[list[str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_roles.append([m["role"] for m in body["messages"]])
            if len(seen_roles) == 1:
                return httpx.Response(
                    200,
                    json={"choices": [{"message": {"content": json.dumps({"new_series": [{"title": "错", "work_ids": [999999, w1]}], "append_to_series": []})}}]},
                )
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps({"new_series": [{"title": "连载", "work_ids": [w1, w2]}], "append_to_series": []})}}]},
            )

        cfg = LlmConfig(api_base="http://127.0.0.1:11434/v1", api_key="", model="qwen2.5:14b", max_retries=0)
        async with AsyncLlmClient(cfg, transport=httpx.MockTransport(handler)) as client:
            res = await link_bucket(client, bucket)
        self.assertTrue(res.ok)
        self.assertEqual(res.retries_used, 1)
        self.assertEqual(seen_roles[0], ["system", "user"])
        self.assertEqual(seen_roles[1], ["system", "user", "assistant", "user"])

        # 2) 网络超时异常必须断开原始 __cause__ 异常链（from None）防止 traceback 泄密
        secret_key = "sk-secret-cause-998877"

        def timeout_handler(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout(f"timeout with Bearer {secret_key}")

        cfg2 = LlmConfig(api_base="https://api.example.com/v1", api_key=secret_key, model="gpt-4o-mini", max_retries=0)
        async with AsyncLlmClient(cfg2, transport=httpx.MockTransport(timeout_handler)) as client2:
            with self.assertRaises(LlmTransientError) as ctx:
                await client2.chat_completion([{"role": "user", "content": "hi"}], json_mode=True)
        self.assertIsNone(ctx.exception.__cause__)
        self.assertNotIn(secret_key, str(ctx.exception))

    async def test_full_mode_with_zero_buckets_clears_old_unlocked_series(self) -> None:
        # 两个标题完全不相关的孤立作品曾被旧任务归入未锁定系列，全量重算时产生 0 候选桶仍应清理旧未锁定系列
        w1 = _seed_work(self.db, source="album_src", creator_id=self.creator_id, work_id="z_1", title="完全独立作品甲", published_at=100)
        w2 = _seed_work(self.db, source="album_src", creator_id=self.creator_id, work_id="z_2", title="无关短篇乙", published_at=200)
        w3 = _seed_work(self.db, source="album_src", creator_id=self.creator_id, work_id="z_3", title="人工锁定甲", published_at=300)
        w4 = _seed_work(self.db, source="album_src", creator_id=self.creator_id, work_id="z_4", title="人工锁定乙", published_at=400)
        self.db.create_series(source="album_src", creator_id=self.creator_id, work_ids=[w1, w2], title="旧AI系列", origin="llm", is_locked=0)
        locked = self.db.create_series(source="album_src", creator_id=self.creator_id, work_ids=[w3, w4], title="人工锁定系列", origin="manual", is_locked=1)

        events: list[dict[str, Any]] = []
        mgr = SeriesAutoLinkJobManager(
            db_provider=lambda _src: self.db,
            broadcast_cb=lambda msg: events.append(msg),
        )
        cfg = LlmConfig(api_base="http://127.0.0.1:11434/v1", api_key="", model="qwen2.5:14b", max_retries=0)
        job = await mgr.start_job(source="album_src", creator_id=self.creator_id, mode="full", llm_config=cfg)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["total_buckets"], 0)
        remaining = self.db.list_folder_series_summary(self.creator_id)
        self.assertEqual([int(s["id"]) for s in remaining], [int(locked["id"])])
        self.assertEqual(self.db.list_folder_exclusions(self.creator_id), set())
        self.assertTrue(
            any(
                e.get("type") == "series_updated"
                and (e.get("data") or {}).get("action") == "auto_link_full_cleared"
                for e in events
            )
        )


if __name__ == "__main__":
    unittest.main()
