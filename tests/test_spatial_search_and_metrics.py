"""沉浸模式搜索分离（作品排除作者 / 虚拟作者聚合 / 作者文件夹解析）与作品互动指标刷新离线单测。"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.db.database import MediaDatabase
from core.db.hub import MultiSourceDatabaseHub
from core.routes.work_metrics import _INFLIGHT, _RECENT_FAIL_AT, handle_refresh_work_metrics
from plugins.pixiv.core_hooks import fetch_work_metrics
from plugins.pixiv.parser import build_work_record, parse_illust_metrics
from plugins.pixiv.work_downloader import enrich_work_metrics


def _seed_creator(db: MediaDatabase, *, source: str, handle: str, display_name: str, folder_rel_path: str = "",
  group_type: str = "", external_id: str = "") -> int:
  with db._write_lock:
    conn = db._get_conn()
    cid = int(conn.execute(
      """
      INSERT INTO creators (source, external_id, handle, display_name, folder_rel_path, group_type, updated_at)
      VALUES (?, ?, ?, ?, ?, ?, 1)
      """,
      (source, external_id, handle, display_name, folder_rel_path, group_type),
    ).lastrowid)
    conn.commit()
    return cid


def _seed_work(db: MediaDatabase, *, source: str, creator_id: int, work_id: str, author_handle: str,
  author_name: str, author_external_id: str = "", title: str = "", content_text: str = "",
  tags: list[dict[str, str]] | None = None, published_at: int = 100) -> int:
  tag_objs = tags or []
  with db._write_lock:
    conn = db._get_conn()
    wid = int(conn.execute(
      """
      INSERT INTO works (
        source, creator_id, work_id, author_external_id, author_handle, author_name,
        title, content_text, published_at, crawled_at, media_count, cover_rel_path,
        has_video, is_favorite, tags_json
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 0, 0, ?)
      """,
      (source, creator_id, work_id, author_external_id, author_handle, author_name, title, content_text,
        published_at, published_at, f"{source}/{work_id}.jpg", json.dumps(tag_objs, ensure_ascii=False)),
    ).lastrowid)
    for tg in tag_objs:
      name = tg["name"]
      ns = tg.get("namespace", "hashtag")
      row = conn.execute("SELECT id FROM tags WHERE name = ? AND namespace = ?", (name, ns)).fetchone()
      tid = int(row["id"]) if row else int(conn.execute(
        "INSERT INTO tags (name, namespace, translated_name) VALUES (?, ?, ?)",
        (name, ns, tg.get("translated_name", "")),
      ).lastrowid)
      conn.execute("INSERT OR IGNORE INTO work_tags (work_id, tag_id) VALUES (?, ?)", (wid, tid))
    db._refresh_creator_stats(conn, creator_id)
    conn.commit()
    db.sync_works_fts_batch([wid])
    return wid


class _FakeResponse:
  def __init__(self, status_code: int, body: dict | None = None):
    self.status_code = status_code
    self._body = body if body is not None else {}

  def json(self):
    return self._body


class _FakeAsyncClient:
  def __init__(self, response: _FakeResponse | Exception):
    self._response = response
    self.calls: list[tuple[str, dict]] = []

  async def get(self, url: str, headers: dict | None = None):
    self.calls.append((url, dict(headers or {})))
    if isinstance(self._response, Exception):
      raise self._response
    return self._response


class _FakeDownloader:
  def __init__(self, response: _FakeResponse | Exception):
    self._response = response
    self.urls: list[str] = []

  def build_request(self, method: str, url: str, headers: dict | None = None):
    return {"method": method, "url": url, "headers": dict(headers or {})}

  async def send(self, req: dict):
    self.urls.append(req["url"])
    if isinstance(self._response, Exception):
      raise self._response
    return self._response


class _FakeContext:
  def __init__(self, server, *, payload: dict | None = None, qs: dict[str, list[str]] | None = None):
    self.server = server
    self._payload = payload if payload is not None else {}
    self.qs = qs or {}
    self.body_bytes = json.dumps(self._payload).encode("utf-8") if payload is not None else b""
    self.responses: list[tuple[int, dict]] = []

  def json_body(self):
    return dict(self._payload)

  def q_str(self, key: str, default: str = "") -> str:
    vals = self.qs.get(key)
    return vals[0] if vals else default

  async def send_json(self, data: dict, status: int = 200) -> None:
    self.responses.append((status, data))


class SearchAndVirtualAuthorsTests(unittest.TestCase):
  def setUp(self) -> None:
    self._tmp = tempfile.TemporaryDirectory()
    self.root = self._tmp.name
    self.db = MediaDatabase(os.path.join(self.root, "media.db"))

  def tearDown(self) -> None:
    self.db.close_all()
    self._tmp.cleanup()

  def test_exclude_author_filters_long_and_short_tokens_but_keeps_content_and_explicit_author(self) -> None:
    # 1. 本地收藏夹中的无文件夹原作者（长名 & 短名）
    fav_cid = _seed_creator(self.db, source="twitter", handle="likes", display_name="喜欢列表",
      folder_rel_path="likes", group_type="favorites")
    w_author_only_long = _seed_work(self.db, source="twitter", creator_id=fav_cid, work_id="101",
      author_handle="kuro_sensei", author_name="黒井老师", title="星空", content_text="晚安")
    w_title_match_long = _seed_work(self.db, source="twitter", creator_id=fav_cid, work_id="102",
      author_handle="other_user", author_name="路人甲", title="致敬黒井老师", content_text="练习")
    w_author_only_short = _seed_work(self.db, source="twitter", creator_id=fav_cid, work_id="103",
      author_handle="zq", author_name="岚风", title="海边", content_text="晴天")
    w_content_match_short = _seed_work(self.db, source="twitter", creator_id=fav_cid, work_id="104",
      author_handle="nobody", author_name="测试者", title="日常", content_text="今天的岚风很舒服")
    w_artist_tag_only = _seed_work(self.db, source="twitter", creator_id=fav_cid, work_id="105",
      author_handle="anon", author_name="匿名", title="画册", content_text="收录",
      tags=[{"name": "黒井老师", "namespace": "artist"}])

    # 默认行为保持不变（兼容旧检索与单测）
    default_long = self.db.query_works_stream(query="黒井老师", exclude_author=False)
    self.assertIn("101", {it["work_id"] for it in default_long["items"]})
    self.assertIn("102", {it["work_id"] for it in default_long["items"]})
    self.assertIn("105", {it["work_id"] for it in default_long["items"]})

    # exclude_author=True：仅命中正文/标题/非作者标签；排除仅命中作者名/handle/artist标签
    excl_long = self.db.query_works_stream(query="黒井老师", exclude_author=True)
    self.assertEqual({it["work_id"] for it in excl_long["items"]}, {"102"})
    self.assertNotEqual(w_author_only_long, w_title_match_long)
    self.assertNotEqual(w_artist_tag_only, w_title_match_long)

    excl_short = self.db.query_works_stream(query="岚风", exclude_author=True)
    self.assertEqual({it["work_id"] for it in excl_short["items"]}, {"104"})
    self.assertNotEqual(w_author_only_short, w_content_match_short)

    # 显式 @作者 语法仍正常命中
    explicit = self.db.query_works_stream(query="@kuro_sensei", exclude_author=True)
    self.assertEqual({it["work_id"] for it in explicit["items"]}, {"101"})

  def test_gallery_include_virtual_authors_and_resolve_creator_id(self) -> None:
    fav_cid = _seed_creator(self.db, source="pixiv", handle="favorites", display_name="我的收藏",
      folder_rel_path="favorites", group_type="favorites")
    real_cid = _seed_creator(self.db, source="pixiv", handle="12345", external_id="12345",
      display_name="真实画师A", folder_rel_path="12345")
    _seed_work(self.db, source="pixiv", creator_id=real_cid, work_id="201",
      author_handle="12345", author_external_id="12345", author_name="真实画师A", title="A1", published_at=10)
    # 同一真实画师的作品也出现在收藏夹，不应产生重复虚拟卡片
    _seed_work(self.db, source="pixiv", creator_id=fav_cid, work_id="202",
      author_handle="12345", author_external_id="12345", author_name="真实画师A", title="A2", published_at=20)
    # 无本地文件夹的原作者 B（仅有收藏夹内作品）
    w_b1 = _seed_work(self.db, source="pixiv", creator_id=fav_cid, work_id="301",
      author_handle="99999", author_external_id="99999", author_name="虚拟画师Star", title="B1", published_at=30)
    _seed_work(self.db, source="pixiv", creator_id=fav_cid, work_id="302",
      author_handle="99999", author_external_id="99999", author_name="虚拟画师Star", title="B2", published_at=40)

    # 默认不返回虚拟作者
    plain = self.db.query_gallery_creators(search="Star", include_virtual_authors=False)
    self.assertEqual(plain["total"], 0)

    # 开启 include_virtual_authors 返回虚拟作者文件夹卡片及预览
    virt = self.db.query_gallery_creators(search="Star", include_virtual_authors=True, preview_limit=4)
    self.assertEqual(virt["total"], 1)
    card = virt["items"][0]
    self.assertEqual(card["id"], 0)
    self.assertTrue(card["is_virtual"])
    self.assertFalse(card["has_folder"])
    self.assertEqual(card["handle"], "99999")
    self.assertEqual(card["work_count"], 2)
    self.assertEqual(len(card["preview_works"]), 2)
    self.assertEqual(card["preview_works"][0]["work_id"], "302")

    # 真实画师不产生重复虚拟卡片
    real_res = self.db.query_gallery_creators(search="真实画师A", include_virtual_authors=True)
    self.assertEqual(real_res["total"], 1)
    self.assertEqual(real_res["items"][0]["id"], real_cid)
    self.assertFalse(real_res["items"][0]["is_virtual"])

    # get_work_detail 解析 author_creator_id（真实返回 real_cid，虚拟返回 None）
    detail_real_in_fav = self.db.get_work_detail(
      int(self.db._get_conn().execute("SELECT id FROM works WHERE work_id='202'").fetchone()["id"])
    )
    self.assertEqual(detail_real_in_fav["author_creator_id"], real_cid)
    detail_virtual = self.db.get_work_detail(w_b1)
    self.assertIsNone(detail_virtual["author_creator_id"])


class PixivMetricsAndRefreshTests(unittest.IsolatedAsyncioTestCase):
  def setUp(self) -> None:
    _INFLIGHT.clear()
    _RECENT_FAIL_AT.clear()
    self._tmp = tempfile.TemporaryDirectory()
    self.root = self._tmp.name
    self.db = MediaDatabase(os.path.join(self.root, "pixiv.db"))
    self.hub = MultiSourceDatabaseHub({"pixiv": self.db})
    self.cid = _seed_creator(self.db, source="pixiv", handle="100", display_name="PixivArtist", folder_rel_path="100")
    self.wid = _seed_work(self.db, source="pixiv", creator_id=self.cid, work_id="12345678",
      author_handle="100", author_name="PixivArtist", title="test")

  def tearDown(self) -> None:
    self.hub.close_all()
    self._tmp.cleanup()

  def test_parse_illust_metrics_and_build_work_record_include_comment_count(self) -> None:
    metrics = parse_illust_metrics({"likeCount": 120, "bookmarkCount": 88, "viewCount": 5432, "commentCount": 9})
    self.assertEqual(metrics, {"like_count": 120, "bookmark_count": 88, "view_count": 5432, "reply_count": 9})
    record, _ = build_work_record(
      work={"id": "99", "userId": "100", "userName": "Art", "title": "t", "description": "", "tags": [],
        "likeCount": 5, "bookmarkCount": 6, "viewCount": 7, "commentCount": 8},
      media_files=[], uid="100", display_name="Art", library_path=".", folder_rel="100",
    )
    self.assertEqual(record["reply_count"], 8)
    self.assertEqual(record["like_count"], 5)

  async def test_fetch_work_metrics_success_and_fault_injection(self) -> None:
    ok_client = _FakeAsyncClient(_FakeResponse(200, {"error": False, "body": {
      "likeCount": 33, "bookmarkCount": 44, "viewCount": 555, "commentCount": 6}}))
    res = await fetch_work_metrics({"work_id": "12345678"}, {"auth": {"cookies": ""}}, client=ok_client)
    self.assertTrue(res["ok"])
    self.assertEqual(res["metrics"]["like_count"], 33)
    self.assertEqual(res["metrics"]["reply_count"], 6)

    # 故障注入 1：HTTP 404
    fail_404 = _FakeAsyncClient(_FakeResponse(404))
    res_404 = await fetch_work_metrics({"work_id": "12345678"}, {}, client=fail_404)
    self.assertFalse(res_404["ok"])

    # 故障注入 2：网络超时异常（确保不抛出、不泄漏 cookie）
    fail_net = _FakeAsyncClient(RuntimeError("secret_cookie=PHPSESSID_abc"))
    res_net = await fetch_work_metrics({"work_id": "12345678"}, {"auth": {"cookies": "PHPSESSID_abc"}}, client=fail_net)
    self.assertFalse(res_net["ok"])
    self.assertNotIn("PHPSESSID_abc", str(res_net.get("error") or ""))

    # 故障注入 3：下载器补全失败时静默保留原数据
    spider = SimpleNamespace(_api_headers=lambda: {})
    work = {"id": "12345678", "bookmarkCount": 12}
    bad_dl = _FakeDownloader(RuntimeError("boom"))
    unchanged = await enrich_work_metrics(spider, work, bad_dl)
    self.assertEqual(unchanged, work)

  async def test_refresh_metrics_route_persists_caches_and_cools_down_failures(self) -> None:
    calls = 0

    async def fake_fetch(detail, cfg):
      nonlocal calls
      calls += 1
      return {"ok": True, "metrics": {"like_count": 77, "bookmark_count": 55, "view_count": 999, "reply_count": 4}}

    plugin = SimpleNamespace(
      manifest={"supports_work_metrics_refresh": True},
      get_hooks=lambda: SimpleNamespace(get=lambda name: fake_fetch if name == "fetch_work_metrics" else None),
      load_raw_config=lambda: {},
    )
    broadcasts: list[dict] = []
    srv = SimpleNamespace(
      db=self.hub,
      plugin_manager=SimpleNamespace(get_plugin=lambda src: plugin if src == "pixiv" else None),
      broadcast_sync=lambda msg: broadcasts.append(msg),
    )

    ctx1 = _FakeContext(srv, payload={"source": "pixiv"})
    await handle_refresh_work_metrics(ctx1, self.wid)
    self.assertEqual(ctx1.responses[0][0], 200)
    self.assertTrue(ctx1.responses[0][1]["ok"])
    self.assertEqual(calls, 1)

    detail = self.db.get_work_detail(self.wid)
    self.assertEqual(detail["like_count"], 77)
    self.assertEqual(detail["bookmark_count"], 55)
    self.assertEqual(detail["view_count"], 999)
    self.assertEqual(detail["reply_count"], 4)
    self.assertGreater(int(detail["extra_metadata"]["metrics_synced_at"]), 0)
    self.assertEqual(len(broadcasts), 1)

    # 第二次调用命中 metrics_synced_at 缓存，不再请求上游
    ctx2 = _FakeContext(srv, payload={"source": "pixiv"})
    await handle_refresh_work_metrics(ctx2, self.wid)
    self.assertTrue(ctx2.responses[0][1]["skipped"])
    self.assertEqual(calls, 1)

    # 故障注入：失败后进入冷却窗口，不反复打接口
    wid2 = _seed_work(self.db, source="pixiv", creator_id=self.cid, work_id="87654321",
      author_handle="100", author_name="PixivArtist", title="fail")
    fail_calls = 0

    async def fail_fetch(detail, cfg):
      nonlocal fail_calls
      fail_calls += 1
      return {"ok": False, "error": "upstream error"}

    plugin.get_hooks = lambda: SimpleNamespace(get=lambda name: fail_fetch if name == "fetch_work_metrics" else None)
    ctx_f1 = _FakeContext(srv, payload={"source": "pixiv"})
    await handle_refresh_work_metrics(ctx_f1, wid2)
    self.assertFalse(ctx_f1.responses[0][1]["ok"])
    self.assertEqual(fail_calls, 1)
    ctx_f2 = _FakeContext(srv, payload={"source": "pixiv"})
    await handle_refresh_work_metrics(ctx_f2, wid2)
    self.assertEqual(ctx_f2.responses[0][1].get("reason"), "cooldown")
    self.assertEqual(fail_calls, 1)


if __name__ == "__main__":
  unittest.main()
