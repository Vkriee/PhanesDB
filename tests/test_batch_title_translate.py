"""离线测试：已入库本子标题批量 LLM 翻译后台任务、微批事务落库、FTS 同步与薄路由。"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from typing import Any

import httpx

from core.db.database import MediaDatabase
from core.llm.batch_title_job import (
    CACHE_FILENAME,
    JOB_TYPE_TRANSLATE_TITLES,
    PluginJobConflictError,
    TitleTranslateJobManager,
    normalize_translate_action_params,
)
from core.plugin_manager.helpers import SECRET_MASK_SENTINEL
from core.routes.context import RequestContext
from core.routes.plugin_jobs import handle_plugin_jobs_routes


class _FakePlugin:
    def __init__(
        self,
        *,
        plugin_id: str,
        source: str,
        plugin_dir: str,
        project_root: str,
        raw_cfg: dict[str, Any] | None = None,
        schema: dict[str, Any] | None = None,
    ) -> None:
        self.id = plugin_id
        self.source = source
        self.plugin_dir = plugin_dir
        self.project_root = project_root
        self._raw_cfg = raw_cfg if raw_cfg is not None else {}
        self._schema = schema if schema is not None else {"plugin_id": plugin_id, "pages": []}

    def load_schema(self) -> dict[str, Any]:
        return self._schema

    def load_raw_config(self) -> dict[str, Any]:
        return json.loads(json.dumps(self._raw_cfg))

    def load_config(self, *, resolve_global: bool = True) -> dict[str, Any]:
        return json.loads(json.dumps(self._raw_cfg))


class _FakePluginManager:
    def __init__(self, plugins: dict[str, _FakePlugin]) -> None:
        self._plugins = plugins

    def get_plugin(self, plugin_id: str) -> _FakePlugin:
        if plugin_id not in self._plugins:
            raise KeyError(f"未找到插件: {plugin_id}")
        return self._plugins[plugin_id]


class _FakeServer:
    def __init__(self, pm: _FakePluginManager, mgr: TitleTranslateJobManager) -> None:
        self.plugin_manager = pm
        self.title_translate_job_manager = mgr
        self.last_status = 0
        self.last_json: Any = None

    async def _send_json(self, writer: Any, payload: Any, *, status: int = 200, **kwargs: Any) -> None:
        self.last_status = status
        self.last_json = payload


class _FakeWriter:
    def is_closing(self) -> bool:
        return False


def _make_ctx(srv: _FakeServer, method: str, path: str, body: dict[str, Any] | None = None) -> RequestContext:
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
    return RequestContext(
        server=srv,  # type: ignore[arg-type]
        method=method,
        path=path,
        qs={},
        headers={},
        body_bytes=raw,
        writer=_FakeWriter(),  # type: ignore[arg-type]
        keep_alive=False,
    )


def _seed_creator(db: MediaDatabase, source: str, handle: str, name: str = "") -> int:
    with db._write_lock:
        conn = db._get_conn()
        cur = conn.execute(
            "INSERT INTO creators(source, handle, display_name, updated_at) VALUES (?, ?, ?, 1)",
            (source, handle, name or handle),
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
    content_text: str = "",
    tags: list[dict[str, str]] | None = None,
    extra_meta: dict[str, Any] | None = None,
    trashed_at: int = 0,
) -> int:
    with db._write_lock:
        conn = db._get_conn()
        cur = conn.execute(
            """
            INSERT INTO works(
                source, work_id, creator_id, title, content_text,
                tags_json, extra_metadata_json, trashed_at, published_at, crawled_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 100, 100)
            """,
            (
                source,
                work_id,
                creator_id,
                title,
                content_text,
                json.dumps(tags or [], ensure_ascii=False),
                json.dumps(extra_meta or {}, ensure_ascii=False),
                trashed_at,
            ),
        )
        wid = int(cur.lastrowid)
        db._sync_work_fts(conn, wid)
        conn.commit()
        return wid


def _get_work(db: MediaDatabase, row_id: int) -> dict[str, Any]:
    row = db._get_conn().execute(
        "SELECT id, work_id, title, content_text, tags_json, extra_metadata_json FROM works WHERE id = ?",
        (row_id,),
    ).fetchone()
    assert row is not None
    return dict(row)


def _fts_search(db: MediaDatabase, query: str) -> list[int]:
    rows = db._get_conn().execute(
        "SELECT rowid FROM works_fts WHERE works_fts MATCH ?",
        (query,),
    ).fetchall()
    return [int(r[0]) for r in rows]


def _llm_json_response(payload: dict[str, Any], status_code: int = 200) -> httpx.Response:
    return httpx.Response(
        status_code,
        json={"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]},
    )


async def _wait_job_done(mgr: TitleTranslateJobManager, plugin: _FakePlugin, timeout: float = 5.0) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        st = await mgr.get_status(plugin, JOB_TYPE_TRANSLATE_TITLES)
        if st["status"] != "running":
            return st
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"任务未在 {timeout}s 内结束: {st}")
        await asyncio.sleep(0.02)


class TestBatchTitleTranslateJob(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = self._tmp.name
        self.plugin_dir = os.path.join(self.tmp_dir, "plugins", "demo_site")
        os.makedirs(self.plugin_dir, exist_ok=True)
        self.db_path = os.path.join(self.tmp_dir, "demo_site.db")
        self.db = MediaDatabase(self.db_path)
        self.ws_events: list[dict[str, Any]] = []
        self.lib_changed_calls = 0

        self.settings = {
            "plugins_global": {
                "llm": {
                    "api_base": "http://127.0.0.1:11434/v1",
                    "api_key": "",
                    "model": "test-model",
                    "timeout_sec": 15,
                    "max_retries": 0,
                }
            }
        }
        self.schema = {
            "plugin_id": "demo_site",
            "pages": [
                {
                    "id": "core",
                    "sections": [
                        {
                            "id": "switches",
                            "fields": [
                                {"key": "llm.api_key", "type": "secret_text"},
                                {
                                    "key": "job_translate",
                                    "type": "action_job",
                                    "job_type": JOB_TYPE_TRANSLATE_TITLES,
                                    "action_params": {
                                        "prefer_jp_content_text": True,
                                        "jp_tag_namespace": "misc",
                                    },
                                },
                            ],
                        }
                    ],
                }
            ],
        }
        self.plugin = _FakePlugin(
            plugin_id="demo_site",
            source="demo_site",
            plugin_dir=self.plugin_dir,
            project_root=self.tmp_dir,
            raw_cfg={},
            schema=self.schema,
        )

    def tearDown(self) -> None:
        self.db.close_all()
        self._tmp.cleanup()

    def _make_manager(self, transport: httpx.AsyncBaseTransport, **kwargs: Any) -> TitleTranslateJobManager:
        def _on_changed() -> None:
            self.lib_changed_calls += 1

        return TitleTranslateJobManager(
            db_provider=lambda _src: self.db,
            broadcast_cb=self.ws_events.append,
            settings_provider=lambda: self.settings,
            on_library_changed=_on_changed,
            transport=transport,
            ws_throttle_s=0.0,
            **kwargs,
        )

    async def test_skip_translated_english_included_fts_sync_and_disk_untouched(self) -> None:
        # 构造本地媒体目录，验证零改名/移动
        gallery_dir = os.path.join(self.tmp_dir, "library", "0_Fav", "OriginalFolder(100)")
        os.makedirs(gallery_dir, exist_ok=True)
        img_file = os.path.join(gallery_dir, "001.jpg")
        with open(img_file, "wb") as f:
            f.write(b"fakeimg")

        cid = _seed_creator(self.db, "demo_site", "fav_0", "Fav 0")
        done_id = _seed_work(
            self.db, source="demo_site", creator_id=cid, work_id="1",
            title="已翻标题", extra_meta={"title_translated": True, "original_title": "Old Title"},
        )
        en_id = _seed_work(
            self.db, source="demo_site", creator_id=cid, work_id="2",
            title="English Summer Adventure Vol.1", content_text="",
        )
        jp_id = _seed_work(
            self.db, source="demo_site", creator_id=cid, work_id="3",
            title="Fallback Roman Title", content_text="(C103) [Circle] 夏の約束 [中国翻訳]",
        )
        _seed_work(
            self.db, source="demo_site", creator_id=cid, work_id="4",
            title="Trashed Item", trashed_at=12345,
        )

        called_prompts: list[str] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            prompt = body["messages"][-1]["content"]
            called_prompts.append(prompt)
            if "English Summer" in prompt:
                return _llm_json_response({"zh_title": "夏日英文冒险 卷1", "original_jp_title": ""})
            if "夏の約束" in prompt:
                return _llm_json_response({"zh_title": "夏日约定中文版", "original_jp_title": "[Circle] 夏の約束 [無修正]"})
            return _llm_json_response({"zh_title": "未知", "original_jp_title": ""})

        mgr = self._make_manager(httpx.MockTransport(_handler))

        # 空闲态统计
        idle = await mgr.get_status(self.plugin, JOB_TYPE_TRANSLATE_TITLES)
        self.assertEqual(idle["status"], "idle")
        self.assertEqual(idle["total_works"], 3)
        self.assertEqual(idle["translated_works"], 1)
        self.assertEqual(idle["pending_works"], 2)

        started = await mgr.start_job(self.plugin, JOB_TYPE_TRANSLATE_TITLES)
        self.assertEqual(started["status"], "running")
        final = await _wait_job_done(mgr, self.plugin)

        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["skipped_works"], 1)
        self.assertEqual(final["updated_works"], 2)
        self.assertEqual(final["failed_works"], 0)
        self.assertEqual(len(called_prompts), 2)
        self.assertEqual(self.lib_changed_calls, 1)

        # 已翻作品保持不动
        done_row = _get_work(self.db, done_id)
        self.assertEqual(done_row["title"], "已翻标题")

        # 英文标题未被跳过且已更新
        en_row = _get_work(self.db, en_id)
        self.assertEqual(en_row["title"], "夏日英文冒险 卷1")
        en_meta = json.loads(en_row["extra_metadata_json"])
        self.assertTrue(en_meta["title_translated"])
        self.assertEqual(en_meta["original_title"], "English Summer Adventure Vol.1")
        self.assertEqual(en_meta["title_translated_model"], "test-model")
        self.assertGreater(en_meta["title_translated_at"], 0)

        # prefer_jp_content_text=True 时使用 content_text 且 jp_tag 写入 misc 命名空间
        jp_row = _get_work(self.db, jp_id)
        self.assertEqual(jp_row["title"], "夏日约定中文版")
        jp_tags = json.loads(jp_row["tags_json"])
        self.assertTrue(any(t["name"] == "夏の約束" and t["namespace"] == "misc" for t in jp_tags))
        wt_rows = self.db._get_conn().execute(
            "SELECT t.name, t.namespace FROM work_tags wt JOIN tags t ON t.id = wt.tag_id WHERE wt.work_id = ?",
            (jp_id,),
        ).fetchall()
        self.assertTrue(any(r["name"] == "夏の約束" and r["namespace"] == "misc" for r in wt_rows))

        # FTS5 可搜到译名与日文原名标签
        self.assertIn(en_id, _fts_search(self.db, '"夏日英文冒险"'))
        self.assertIn(jp_id, _fts_search(self.db, '"夏日约定中文版"'))
        self.assertIn(jp_id, _fts_search(self.db, '"夏の約束"'))

        # 本地目录零变动
        self.assertTrue(os.path.isdir(gallery_dir))
        self.assertTrue(os.path.isfile(img_file))

        # 缓存原子落盘且无残余 .tmp
        data_dir = os.path.join(self.plugin_dir, "data")
        cache_path = os.path.join(data_dir, CACHE_FILENAME)
        self.assertTrue(os.path.isfile(cache_path))
        self.assertFalse(any(".tmp." in fn for fn in os.listdir(data_dir)))

        # WS 完成事件已发出
        self.assertTrue(any(e["type"] == "plugin_title_translate_done" for e in self.ws_events))

        # 清除标记后再次运行应命中缓存（0 次 LLM 调用）
        with self.db._write_lock:
            conn = self.db._get_conn()
            conn.execute("UPDATE works SET extra_metadata_json = '{}' WHERE id = ?", (jp_id,))
            conn.commit()
        called_prompts.clear()
        await mgr.start_job(self.plugin, JOB_TYPE_TRANSLATE_TITLES)
        final2 = await _wait_job_done(mgr, self.plugin)
        self.assertEqual(final2["status"], "completed")
        self.assertEqual(final2["updated_works"], 1)
        self.assertEqual(len(called_prompts), 0)

    async def test_multi_replica_single_llm_call_and_ignore_synopsis(self) -> None:
        cid_a = _seed_creator(self.db, "demo_site", "fav_a", "Fav A")
        cid_b = _seed_creator(self.db, "demo_site", "fav_b", "Fav B")
        synopsis = "这是一段很长的本子简介描述，绝对不能传给翻译器"
        row_a = _seed_work(
            self.db, source="demo_site", creator_id=cid_a, work_id="9988",
            title="元のタイトル [中国翻訳]", content_text=synopsis,
        )
        row_b = _seed_work(
            self.db, source="demo_site", creator_id=cid_b, work_id="9988",
            title="元のタイトル [中国翻訳]", content_text=synopsis,
        )
        seen_prompts: list[str] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_prompts.append(body["messages"][-1]["content"])
            return _llm_json_response({"zh_title": "原始标题译文", "original_jp_title": "元のタイトル"})

        mgr = self._make_manager(httpx.MockTransport(_handler))
        await mgr.start_job(
            self.plugin,
            JOB_TYPE_TRANSLATE_TITLES,
            action_params={"prefer_jp_content_text": False, "jp_tag_namespace": "hashtag"},
        )
        final = await _wait_job_done(mgr, self.plugin)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(len(seen_prompts), 1)
        self.assertNotIn(synopsis, seen_prompts[0])
        self.assertEqual(final["updated_works"], 1)
        self.assertEqual(final["updated_rows"], 2)

        for rid in (row_a, row_b):
            r = _get_work(self.db, rid)
            self.assertEqual(r["title"], "原始标题译文")
            meta = json.loads(r["extra_metadata_json"])
            self.assertTrue(meta["title_translated"])
            self.assertEqual(meta["original_title"], "元のタイトル [中国翻訳]")
            tags = json.loads(r["tags_json"])
            self.assertTrue(any(t["name"] == "元のタイトル" and t["namespace"] == "hashtag" for t in tags))
        self.assertEqual(set(_fts_search(self.db, '"原始标题译文"')), {row_a, row_b})

    async def test_failure_does_not_overwrite_or_mark_translated(self) -> None:
        cid = _seed_creator(self.db, "demo_site", "fav_0")
        bad_empty = _seed_work(self.db, source="demo_site", creator_id=cid, work_id="10", title="Empty Reply Title")
        bad_err = _seed_work(self.db, source="demo_site", creator_id=cid, work_id="11", title="Server Error Title")

        def _handler(request: httpx.Request) -> httpx.Response:
            prompt = json.loads(request.content.decode("utf-8"))["messages"][-1]["content"]
            if "Empty Reply" in prompt:
                return _llm_json_response({"zh_title": "   ", "original_jp_title": ""})
            return httpx.Response(500, json={"error": {"message": "boom"}})

        mgr = self._make_manager(httpx.MockTransport(_handler), concurrency=1)
        await mgr.start_job(self.plugin, JOB_TYPE_TRANSLATE_TITLES)
        final = await _wait_job_done(mgr, self.plugin)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["failed_works"], 2)
        self.assertEqual(final["updated_works"], 0)
        self.assertEqual(self.lib_changed_calls, 0)

        for rid, orig in ((bad_empty, "Empty Reply Title"), (bad_err, "Server Error Title")):
            r = _get_work(self.db, rid)
            self.assertEqual(r["title"], orig)
            self.assertFalse(json.loads(r["extra_metadata_json"]).get("title_translated"))

    async def test_auth_error_circuit_breaks_and_redacts_secret(self) -> None:
        secret_key = "sk-super-secret-token-987654"
        self.settings["plugins_global"]["llm"]["api_base"] = "https://example.invalid/v1"
        self.settings["plugins_global"]["llm"]["api_key"] = secret_key

        cid = _seed_creator(self.db, "demo_site", "fav_0")
        for i in range(6):
            _seed_work(self.db, source="demo_site", creator_id=cid, work_id=str(100 + i), title=f"Book {i}")

        calls = 0

        def _handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(401, json={"error": {"message": f"Invalid key {secret_key} Bearer {secret_key}"}})

        mgr = self._make_manager(httpx.MockTransport(_handler), concurrency=1)
        await mgr.start_job(self.plugin, JOB_TYPE_TRANSLATE_TITLES)
        final = await _wait_job_done(mgr, self.plugin)

        self.assertEqual(final["status"], "failed")
        self.assertEqual(calls, 1)  # 遇 401 立即熔断
        self.assertNotIn(secret_key, final["error"])
        for ev in self.ws_events:
            self.assertNotIn(secret_key, json.dumps(ev, ensure_ascii=False))

    async def test_cancel_preserves_committed_micro_batch(self) -> None:
        cid = _seed_creator(self.db, "demo_site", "fav_0")
        row_ids = [
            _seed_work(self.db, source="demo_site", creator_id=cid, work_id=str(200 + i), title=f"CancelBook {i}")
            for i in range(6)
        ]
        first_batch_done = asyncio.Event()
        calls = 0

        async def _handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls <= 2:
                return _llm_json_response({"zh_title": f"已翻 {calls}", "original_jp_title": ""})
            first_batch_done.set()
            await asyncio.sleep(5.0)
            return _llm_json_response({"zh_title": "晚到", "original_jp_title": ""})

        mgr = self._make_manager(httpx.MockTransport(_handler), concurrency=1, batch_commit_size=2)
        await mgr.start_job(self.plugin, JOB_TYPE_TRANSLATE_TITLES)
        await asyncio.wait_for(first_batch_done.wait(), timeout=3.0)
        cancelled = await mgr.cancel_job(self.plugin.id, JOB_TYPE_TRANSLATE_TITLES)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["updated_works"], 2)

        translated_count = sum(
            1 for rid in row_ids if json.loads(_get_work(self.db, rid)["extra_metadata_json"]).get("title_translated")
        )
        self.assertEqual(translated_count, 2)

    async def test_routes_400_404_409_and_secret_restore(self) -> None:
        self.settings["plugins_global"]["llm"] = {"api_base": "", "api_key": "", "model": ""}
        real_secret = "sk-stored-plugin-key-555555"
        self.plugin._raw_cfg = {"llm": {"api_base": "https://api.example.invalid/v1", "api_key": real_secret, "model": "m1"}}

        auth_seen: list[str] = []
        hold_ev = asyncio.Event()

        async def _handler(request: httpx.Request) -> httpx.Response:
            auth_seen.append(request.headers.get("authorization", ""))
            await hold_ev.wait()
            return _llm_json_response({"zh_title": "译名", "original_jp_title": ""})

        mgr = self._make_manager(httpx.MockTransport(_handler), concurrency=1)
        srv = _FakeServer(_FakePluginManager({self.plugin.id: self.plugin}), mgr)

        # 未知插件 / 未知 job_type -> 404
        await handle_plugin_jobs_routes(_make_ctx(srv, "GET", "/api/plugins/missing/jobs/translate_existing_titles"))
        self.assertEqual(srv.last_status, 404)
        await handle_plugin_jobs_routes(_make_ctx(srv, "POST", "/api/plugins/demo_site/jobs/unknown_job", {}))
        self.assertEqual(srv.last_status, 404)

        # LLM 未配置 -> 400 Fail-Fast
        self.plugin._raw_cfg = {}
        await handle_plugin_jobs_routes(_make_ctx(srv, "POST", "/api/plugins/demo_site/jobs/translate_existing_titles", {}))
        self.assertEqual(srv.last_status, 400)
        self.assertEqual(srv.last_json["error"], "llm_not_configured")

        # 恢复脱敏哨兵并用 config_override 发起 -> 202，再重复启动 -> 409
        cid = _seed_creator(self.db, "demo_site", "fav_0")
        _seed_work(self.db, source="demo_site", creator_id=cid, work_id="500", title="One Book")
        self.plugin._raw_cfg = {"llm": {"api_base": "https://api.example.invalid/v1", "api_key": real_secret, "model": "m1"}}
        await handle_plugin_jobs_routes(
            _make_ctx(
                srv, "POST", "/api/plugins/demo_site/jobs/translate_existing_titles",
                {"config_override": {"llm": {"api_key": SECRET_MASK_SENTINEL}}},
            )
        )
        self.assertEqual(srv.last_status, 202)
        await handle_plugin_jobs_routes(_make_ctx(srv, "POST", "/api/plugins/demo_site/jobs/translate_existing_titles", {}))
        self.assertEqual(srv.last_status, 409)

        hold_ev.set()
        final = await _wait_job_done(mgr, self.plugin)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(auth_seen, [f"Bearer {real_secret}"])

        # 默认无 action_job 声明时回退安全默认值
        prefer_jp, ns = normalize_translate_action_params(None, schema={"pages": []})
        self.assertFalse(prefer_jp)
        self.assertEqual(ns, "hashtag")


if __name__ == "__main__":
    unittest.main()
