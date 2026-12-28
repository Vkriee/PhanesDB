"""T5 后端单元测试：统一文件夹角色标注、长期同步配置关联与故障降级。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from typing import Any

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.db import MediaDatabase, MultiSourceDatabaseHub, SourceCapabilities  # noqa: E402
from core.routes import RequestContext  # noqa: E402
from core.routes.folder_role import (  # noqa: E402
    annotate_creator_folder_role,
    annotate_creators_list,
    annotate_creators_tree,
)
from core.routes.library import handle_library_routes  # noqa: E402
from plugins.douyin import core_hooks as douyin_hooks  # noqa: E402
from plugins.ehentai import core_hooks as ehentai_hooks  # noqa: E402
from plugins.hunter import core_hooks as hunter_hooks  # noqa: E402
from plugins.jmcomic import core_hooks as jmcomic_hooks  # noqa: E402
from plugins.pixiv import core_hooks as pixiv_hooks  # noqa: E402
from plugins.twitter import core_hooks as twitter_hooks  # noqa: E402


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _wrap_hooks(mod: Any) -> SimpleNamespace:
    return SimpleNamespace(
        get=lambda name: getattr(mod, name, None) if callable(getattr(mod, name, None)) else None,
        has=lambda name: callable(getattr(mod, name, None)),
    )


class _DummyPlugin:
    def __init__(self, source: str, config: dict[str, Any], hooks_mod: Any, manifest: dict[str, Any] | None = None) -> None:
        self.id = source
        self.source = source
        self._config = json.loads(json.dumps(config))
        self._hooks_mod = hooks_mod
        self.manifest = manifest if manifest is not None else {}
        self.load_count = 0
        self.save_count = 0

    def load_raw_config(self) -> dict[str, Any]:
        self.load_count += 1
        return json.loads(json.dumps(self._config))

    def load_config(self, *, resolve_global: bool = True) -> dict[str, Any]:
        del resolve_global
        return self.load_raw_config()

    def save_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        merged = _deep_merge(self._config, patch)
        self._config = merged
        self.save_count += 1
        return json.loads(json.dumps(self._config))

    def get_hooks(self) -> SimpleNamespace:
        return _wrap_hooks(self._hooks_mod)


class _FakePluginManager:
    def __init__(self, plugins: dict[str, _DummyPlugin]) -> None:
        self._plugins = plugins
        self.plugins_root = "/tmp/plugins"

    def get_plugin(self, source: str) -> _DummyPlugin | None:
        return self._plugins.get(source)

    def serialize_plugin(self, plugin: _DummyPlugin, probe_env: bool = False) -> dict[str, Any]:
        del probe_env
        return {"id": plugin.id, "source": plugin.source, "config": plugin.load_raw_config()}

    def list_plugins(self, probe_env: bool = False) -> list[dict[str, Any]]:
        del probe_env
        return [self.serialize_plugin(p) for p in self._plugins.values()]


class _FakeServer:
    def __init__(self, db: Any, pm: _FakePluginManager) -> None:
        self.db = db
        self.plugin_manager = pm
        self.events: list[dict[str, Any]] = []
        self.responses: list[tuple[int, Any]] = []
        self.snapshot_refreshes = 0
        self.settings: dict[str, Any] = {"ui_state": {"gallery_sort_by": "works_desc"}, "preferences": {}}
        self.ws_url = "ws://127.0.0.1:0/ws"
        self._cached_cache_stats: dict[str, Any] = {}
        self.scan_state: dict[str, Any] = {}
        self._bootstrap_live_ready = False
        self._bootstrap_snapshot: dict[str, Any] | None = None
        self._snapshot_refresh_task = None
        self.updater = SimpleNamespace(get_status=lambda: {})
        self.thumbs = SimpleNamespace(get_cache_stats=lambda: {})

    def get_source_meta(self) -> dict[str, Any]:
        return {}

    def broadcast_sync(self, event: dict[str, Any]) -> None:
        self.events.append(event)

    def schedule_bootstrap_snapshot_refresh(self, delay_sec: float = 1.5) -> None:
        del delay_sec
        self.snapshot_refreshes += 1

    async def _send_json(self, writer: Any, payload: Any, *, status: int = 200, keep_alive: bool = True, cors_origin: Any = None) -> None:
        del writer, keep_alive, cors_origin
        self.responses.append((status, payload))


def _make_ctx(srv: _FakeServer, method: str, path: str, body: dict[str, Any] | None = None, qs: dict[str, list[str]] | None = None) -> RequestContext:
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
    return RequestContext(
        server=srv,  # type: ignore[arg-type]
        method=method,
        path=path,
        qs=qs or {},
        headers={},
        body_bytes=raw,
        writer=SimpleNamespace(is_closing=lambda: False),  # type: ignore[arg-type]
        keep_alive=False,
    )


def _load_manifest(source: str) -> dict[str, Any]:
    p = Path(PROJECT_ROOT) / "plugins" / source / "manifest.json"
    return json.loads(p.read_text(encoding="utf-8"))


class TestFolderRoleAndLink(unittest.TestCase):
    def test_annotate_all_sources_and_roles(self) -> None:
        # local
        self.assertEqual(
            annotate_creator_folder_role({"source": "local", "handle": "my_dir"}, "local", {}, None),
            {"folder_role": "local", "folder_role_label": "本地", "in_target_list": False, "can_link_to_config": False},
        )
        # hunter
        hunter_m = _load_manifest("hunter")
        self.assertEqual(
            annotate_creator_folder_role({"source": "hunter", "handle": "tag_a"}, "hunter", {}, _wrap_hooks(hunter_hooks), manifest=hunter_m),
            {"folder_role": "hunter", "folder_role_label": "", "in_target_list": False, "can_link_to_config": False},
        )
        # twitter
        tw_cfg = {"auth": {"account_name": "me_tw", "uid": "999"}, "targets": {"medias": ["artist_a"]}, "crawler": {"crawl_likes": True}}
        tw_h = _wrap_hooks(twitter_hooks)
        tw_m = _load_manifest("twitter")
        self.assertEqual(
            annotate_creator_folder_role({"handle": "me_tw", "external_id": "999"}, "twitter", tw_cfg, tw_h, manifest=tw_m),
            {"folder_role": "likes", "folder_role_label": "收藏", "in_target_list": True, "can_link_to_config": False},
        )
        self.assertEqual(
            annotate_creator_folder_role({"handle": "artist_a"}, "twitter", tw_cfg, tw_h, manifest=tw_m),
            {"folder_role": "target_list", "folder_role_label": "目标列表", "in_target_list": True, "can_link_to_config": False},
        )
        self.assertEqual(
            annotate_creator_folder_role({"handle": "new_artist"}, "twitter", tw_cfg, tw_h, manifest=tw_m),
            {"folder_role": "unlinked", "folder_role_label": "", "in_target_list": False, "can_link_to_config": True},
        )
        # pixiv
        px_cfg = {"auth": {"uid": "100"}, "targets": {"crawl_my_bookmarks": True, "artist_uids": ["200"]}}
        px_h = _wrap_hooks(pixiv_hooks)
        px_m = _load_manifest("pixiv")
        self.assertEqual(
            annotate_creator_folder_role({"handle": "100", "external_id": "100"}, "pixiv", px_cfg, px_h, manifest=px_m),
            {"folder_role": "likes", "folder_role_label": "收藏", "in_target_list": False, "can_link_to_config": False},
        )
        self.assertEqual(
            annotate_creator_folder_role({"handle": "200", "external_id": "200"}, "pixiv", px_cfg, px_h, manifest=px_m),
            {"folder_role": "target_list", "folder_role_label": "目标列表", "in_target_list": True, "can_link_to_config": False},
        )
        self.assertEqual(
            annotate_creator_folder_role({"handle": "300", "external_id": "300"}, "pixiv", px_cfg, px_h, manifest=px_m),
            {"folder_role": "unlinked", "folder_role_label": "", "in_target_list": False, "can_link_to_config": True},
        )
        # douyin
        dy_sec = "MS4wLjABAAAA" + "x" * 24
        dy_cfg = {"crawler": {"crawl_uncategorized_favorites": False, "disabled_collects_ids": ["77"]}, "targets": {"creators": [dy_sec]}}
        dy_h = _wrap_hooks(douyin_hooks)
        dy_m = _load_manifest("douyin")
        self.assertEqual(
            annotate_creator_folder_role({"handle": "favorites", "group_type": "favorites"}, "douyin", dy_cfg, dy_h, manifest=dy_m),
            {"folder_role": "likes", "folder_role_label": "收藏", "in_target_list": False, "can_link_to_config": False},
        )
        self.assertEqual(
            annotate_creator_folder_role({"handle": "favorites_77", "group_type": "favorites"}, "douyin", dy_cfg, dy_h, manifest=dy_m),
            {"folder_role": "favorite_folder", "folder_role_label": "收藏夹", "in_target_list": False, "can_link_to_config": False},
        )
        self.assertEqual(
            annotate_creator_folder_role({"handle": dy_sec, "external_id": dy_sec}, "douyin", dy_cfg, dy_h, manifest=dy_m),
            {"folder_role": "target_list", "folder_role_label": "目标列表", "in_target_list": True, "can_link_to_config": False},
        )
        self.assertEqual(
            annotate_creator_folder_role({"handle": "MS4wLjABAAAA" + "y" * 24}, "douyin", dy_cfg, dy_h, manifest=dy_m),
            {"folder_role": "unlinked", "folder_role_label": "", "in_target_list": False, "can_link_to_config": True},
        )
        # ehentai
        eh_cfg = {"crawler": {"favcats": [3]}}
        eh_h = _wrap_hooks(ehentai_hooks)
        eh_m = _load_manifest("ehentai")
        self.assertEqual(
            annotate_creator_folder_role({"handle": "favcat_3", "favcat": 3}, "ehentai", eh_cfg, eh_h, manifest=eh_m),
            {"folder_role": "favorite_folder", "folder_role_label": "收藏夹", "in_target_list": True, "can_link_to_config": False},
        )
        self.assertEqual(
            annotate_creator_folder_role({"handle": "favcat_5", "favcat": 5}, "ehentai", eh_cfg, eh_h, manifest=eh_m),
            {"folder_role": "favorite_folder", "folder_role_label": "收藏夹", "in_target_list": False, "can_link_to_config": False},
        )
        # jmcomic
        jm_cfg = {"targets": {"authors": ["AuthorA"]}, "crawler": {"disabled_collects_ids": ["9"]}}
        jm_h = _wrap_hooks(jmcomic_hooks)
        jm_m = _load_manifest("jmcomic")
        self.assertEqual(
            annotate_creator_folder_role({"handle": "local_favorites", "folder_rel_path": "本地收藏"}, "jmcomic", jm_cfg, jm_h, manifest=jm_m),
            {"folder_role": "favorite_folder", "folder_role_label": "收藏夹", "in_target_list": False, "can_link_to_config": False},
        )
        self.assertEqual(
            annotate_creator_folder_role({"handle": "fav_9", "group_type": "favorites"}, "jmcomic", jm_cfg, jm_h, manifest=jm_m),
            {"folder_role": "favorite_folder", "folder_role_label": "收藏夹", "in_target_list": False, "can_link_to_config": False},
        )
        self.assertEqual(
            annotate_creator_folder_role({"handle": "AuthorA", "display_name": "AuthorA", "group_type": "author"}, "jmcomic", jm_cfg, jm_h, manifest=jm_m),
            {"folder_role": "target_list", "folder_role_label": "目标列表", "in_target_list": True, "can_link_to_config": False},
        )
        self.assertEqual(
            annotate_creator_folder_role({"handle": "AuthorB", "display_name": "AuthorB", "group_type": "author"}, "jmcomic", jm_cfg, jm_h, manifest=jm_m),
            {"folder_role": "unlinked", "folder_role_label": "", "in_target_list": False, "can_link_to_config": True},
        )

    def test_link_folder_to_config_all_plugins_and_idempotency(self) -> None:
        # twitter
        tw_cfg: dict[str, Any] = {"targets": {"medias": ["old_one"]}, "crawler": {"crawl_likes": False}}
        r1 = twitter_hooks.link_folder_to_config({"handle": "@new_user"}, tw_cfg)
        self.assertTrue(r1["ok"] and r1["changed"] and not r1["already_linked"])
        tw_cfg = _deep_merge(tw_cfg, r1["config_patch"])
        r2 = twitter_hooks.link_folder_to_config({"handle": "NEW_USER"}, tw_cfg)
        self.assertTrue(r2["ok"] and not r2["changed"] and r2["already_linked"])
        r_bad = twitter_hooks.link_folder_to_config({"handle": "bad handle!"}, tw_cfg)
        self.assertFalse(r_bad["ok"])
        self.assertTrue(r_bad["reason"])

        # pixiv
        px_cfg: dict[str, Any] = {"targets": {"artist_uids": ["111"]}}
        r1 = pixiv_hooks.link_folder_to_config({"external_id": "222", "handle": "222"}, px_cfg)
        self.assertTrue(r1["ok"] and r1["changed"] and not r1["already_linked"])
        px_cfg = _deep_merge(px_cfg, r1["config_patch"])
        r2 = pixiv_hooks.link_folder_to_config({"external_id": "222"}, px_cfg)
        self.assertTrue(r2["ok"] and not r2["changed"] and r2["already_linked"])
        self.assertFalse(pixiv_hooks.link_folder_to_config({"handle": "not_uid"}, px_cfg)["ok"])

        # douyin
        dy_sec = "MS4wLjABAAAA" + "z" * 24
        dy_cfg: dict[str, Any] = {"crawler": {"crawl_uncategorized_favorites": False, "disabled_collects_ids": ["88"]}, "targets": {"creators": []}}
        r1 = douyin_hooks.link_folder_to_config({"handle": dy_sec, "display_name": "DyA"}, dy_cfg)
        self.assertTrue(r1["ok"] and r1["changed"] and not r1["already_linked"])
        dy_cfg = _deep_merge(dy_cfg, r1["config_patch"])
        r2 = douyin_hooks.link_folder_to_config({"external_id": dy_sec, "handle": dy_sec}, dy_cfg)
        self.assertTrue(r2["ok"] and not r2["changed"] and r2["already_linked"])
        r_col = douyin_hooks.link_folder_to_config({"handle": "favorites_88", "display_name": "精选"}, dy_cfg)
        self.assertTrue(r_col["ok"] and r_col["changed"])
        dy_cfg = _deep_merge(dy_cfg, r_col["config_patch"])
        self.assertTrue(douyin_hooks.link_folder_to_config({"handle": "favorites_88"}, dy_cfg)["already_linked"])
        self.assertFalse(douyin_hooks.link_folder_to_config({"handle": "short"}, dy_cfg)["ok"])

        # ehentai
        eh_cfg: dict[str, Any] = {"crawler": {"favcats": [1]}}
        r1 = ehentai_hooks.link_folder_to_config({"handle": "favcat_3", "favcat": 3, "display_name": "Fav3"}, eh_cfg)
        self.assertTrue(r1["ok"] and r1["changed"] and not r1["already_linked"])
        self.assertEqual(r1["config_patch"], {"crawler": {"favcats": [1, 3]}})
        eh_cfg = _deep_merge(eh_cfg, r1["config_patch"])
        r2 = ehentai_hooks.link_folder_to_config({"handle": "favcat_3", "favcat": 3}, eh_cfg)
        self.assertTrue(r2["ok"] and not r2["changed"] and r2["already_linked"])
        self.assertFalse(ehentai_hooks.link_folder_to_config({"handle": "unknown"}, eh_cfg)["ok"])

        # jmcomic
        jm_cfg: dict[str, Any] = {"targets": {"authors": ["OldAuthor"]}, "crawler": {"disabled_collects_ids": ["12"]}}
        self.assertFalse(jmcomic_hooks.link_folder_to_config({"handle": "local_favorites", "folder_rel_path": "本地收藏"}, jm_cfg)["ok"])
        r1 = jmcomic_hooks.link_folder_to_config({"handle": "NewAuthor", "display_name": "NewAuthor", "group_type": "author"}, jm_cfg)
        self.assertTrue(r1["ok"] and r1["changed"] and not r1["already_linked"])
        jm_cfg = _deep_merge(jm_cfg, r1["config_patch"])
        r2 = jmcomic_hooks.link_folder_to_config({"handle": "newauthor", "display_name": "newauthor", "group_type": "author"}, jm_cfg)
        self.assertTrue(r2["ok"] and not r2["changed"] and r2["already_linked"])
        r_fav = jmcomic_hooks.link_folder_to_config({"handle": "fav_12", "display_name": "收藏12"}, jm_cfg)
        self.assertTrue(r_fav["ok"] and r_fav["changed"])
        jm_cfg = _deep_merge(jm_cfg, r_fav["config_patch"])
        self.assertTrue(jmcomic_hooks.link_folder_to_config({"handle": "fav_12"}, jm_cfg)["already_linked"])

        # hunter
        r_h = hunter_hooks.link_folder_to_config({"handle": "pool_1"}, {})
        self.assertFalse(r_h["ok"])
        self.assertEqual(r_h["reason"], "哈基米捕猎图集不支持加入长期同步目标")

    def test_batch_annotation_reads_config_once_and_degrades_on_hook_error(self) -> None:
        tw_plugin = _DummyPlugin("twitter", {"targets": {"medias": ["a1"]}}, twitter_hooks, _load_manifest("twitter"))

        def _boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("hook exploded")

        broken_mod = SimpleNamespace(
            resolve_folder_role=_boom,
            inspect_folder_config_link=_boom,
            link_folder_to_config=lambda c, cfg: {"ok": False, "reason": "broken"},
        )
        broken_plugin = _DummyPlugin("pixiv", {}, broken_mod, _load_manifest("pixiv"))
        pm = _FakePluginManager({"twitter": tw_plugin, "pixiv": broken_plugin})

        items = [
            {"id": 1, "source": "twitter", "handle": "a1"},
            {"id": 2, "source": "twitter", "handle": "a2"},
            {"id": 3, "source": "twitter", "handle": "a3"},
            {"id": 4, "source": "pixiv", "handle": "123"},
            {"id": 5, "source": "local", "handle": "dir1"},
        ]
        annotated = annotate_creators_list(items, pm)
        self.assertEqual(len(annotated), 5)
        self.assertEqual(tw_plugin.load_count, 1)
        self.assertEqual(broken_plugin.load_count, 1)
        self.assertEqual(annotated[0]["folder_role"], "target_list")
        self.assertEqual(annotated[1]["folder_role"], "unlinked")
        self.assertTrue(annotated[1]["can_link_to_config"])
        self.assertEqual(annotated[3]["folder_role"], "unlinked")
        self.assertEqual(annotated[4]["folder_role"], "local")
        # 确认未原地污染原始列表字典
        self.assertNotIn("folder_role", items[0])

    def test_rest_routes_and_link_config_endpoint(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                tp = Path(td)
                tw_db = MediaDatabase(str(tp / "tw.db"), library_root=str(tp / "tw"), capabilities=SourceCapabilities())
                ht_db = MediaDatabase(str(tp / "ht.db"), library_root=str(tp / "ht"), capabilities=SourceCapabilities())
                lc_db = MediaDatabase(str(tp / "lc.db"), library_root=str(tp / "lc"), capabilities=SourceCapabilities())
                try:
                    tw_db.upsert_crawled_works_batch(
                        [{"source": "twitter", "work_id": "1", "creator_handle": "unlinked_tw", "creator_display_name": "Unlinked", "folder_rel_path": "unlinked_tw", "title": "t1", "media_files": []}]
                    )
                    ht_db.upsert_crawled_works_batch(
                        [{"source": "hunter", "work_id": "2", "creator_handle": "hunt_1", "creator_display_name": "Hunt", "folder_rel_path": "hunt_1", "title": "h1", "media_files": []}]
                    )
                    lc_db.upsert_crawled_works_batch(
                        [{"source": "local", "work_id": "3", "creator_handle": "local_1", "creator_display_name": "Local", "folder_rel_path": "local_1", "title": "l1", "media_files": []}]
                    )
                    hub = MultiSourceDatabaseHub({"twitter": tw_db, "hunter": ht_db, "local": lc_db})

                    tw_cid = int(tw_db._get_conn().execute("SELECT id FROM creators WHERE handle = 'unlinked_tw'").fetchone()["id"])
                    ht_cid = int(ht_db._get_conn().execute("SELECT id FROM creators WHERE handle = 'hunt_1'").fetchone()["id"])
                    lc_cid = int(lc_db._get_conn().execute("SELECT id FROM creators WHERE handle = 'local_1'").fetchone()["id"])

                    tw_plugin = _DummyPlugin("twitter", {"targets": {"medias": []}, "crawler": {"crawl_likes": True}}, twitter_hooks, _load_manifest("twitter"))
                    ht_plugin = _DummyPlugin("hunter", {}, hunter_hooks, _load_manifest("hunter"))
                    pm = _FakePluginManager({"twitter": tw_plugin, "hunter": ht_plugin})
                    srv = _FakeServer(hub, pm)

                    # 1. GET /api/creators/{id} 含 4 字段
                    ctx = _make_ctx(srv, "GET", f"/api/creators/{tw_cid}", qs={"source": ["twitter"]})
                    self.assertTrue(await handle_library_routes(ctx))
                    st, data = srv.responses.pop()
                    self.assertEqual(st, 200)
                    self.assertEqual(data["folder_role"], "unlinked")
                    self.assertTrue(data["can_link_to_config"])

                    # 2. GET /api/gallery 含 4 字段
                    ctx = _make_ctx(srv, "GET", "/api/gallery", qs={"source": ["twitter"]})
                    self.assertTrue(await handle_library_routes(ctx))
                    st, data = srv.responses.pop()
                    self.assertEqual(st, 200)
                    self.assertEqual(data["items"][0]["folder_role"], "unlinked")

                    # 3. GET /api/overview 含 4 字段
                    ctx = _make_ctx(srv, "GET", "/api/overview")
                    self.assertTrue(await handle_library_routes(ctx))
                    st, data = srv.responses.pop()
                    self.assertEqual(st, 200)
                    self.assertEqual(data["creators_tree"]["hunter"][0]["folder_role"], "hunter")
                    self.assertEqual(data["creators_tree"]["local"][0]["folder_role"], "local")

                    # 4. GET /api/bootstrap 快照模式不污染原始快照
                    orig_snap = {
                        "summary": {},
                        "creators_tree": {"twitter": [{"id": tw_cid, "source": "twitter", "handle": "unlinked_tw"}]},
                        "gallery_sort_by": "works_desc",
                        "initial_gallery": {"items": [{"id": tw_cid, "source": "twitter", "handle": "unlinked_tw"}]},
                    }
                    srv._bootstrap_snapshot = orig_snap
                    async def _noop_refresh(*_a: Any, **_kw: Any) -> None:
                        return None

                    with (
                        patch("core.routes.library.load_app_settings", return_value={"ui_state": {"gallery_sort_by": "works_desc"}, "preferences": {}}),
                        patch("core.routes.library.reconcile_autostart_setting", side_effect=lambda s: s),
                        patch("core.routes.library._delayed_snapshot_refresh", side_effect=_noop_refresh),
                    ):
                        ctx = _make_ctx(srv, "GET", "/api/bootstrap")
                        self.assertTrue(await handle_library_routes(ctx))
                    st, data = srv.responses.pop()
                    self.assertEqual(st, 200)
                    self.assertEqual(data["creators_tree"]["twitter"][0]["folder_role"], "unlinked")
                    self.assertEqual(data["initial_gallery"]["items"][0]["folder_role"], "unlinked")
                    self.assertNotIn("folder_role", orig_snap["creators_tree"]["twitter"][0])

                    # 5. POST /api/creators/{id}/link-config 缺 source -> 400
                    ctx = _make_ctx(srv, "POST", f"/api/creators/{tw_cid}/link-config", body={})
                    self.assertTrue(await handle_library_routes(ctx))
                    self.assertEqual(srv.responses.pop()[0], 400)

                    # 6. 不存在的 creator -> 404
                    ctx = _make_ctx(srv, "POST", "/api/creators/99999/link-config", body={"source": "twitter"})
                    self.assertTrue(await handle_library_routes(ctx))
                    self.assertEqual(srv.responses.pop()[0], 404)

                    # 7. hunter / local 拒绝 -> 400
                    ctx = _make_ctx(srv, "POST", f"/api/creators/{ht_cid}/link-config", body={"source": "hunter"})
                    self.assertTrue(await handle_library_routes(ctx))
                    self.assertEqual(srv.responses.pop()[0], 400)
                    ctx = _make_ctx(srv, "POST", f"/api/creators/{lc_cid}/link-config", body={"source": "local"})
                    self.assertTrue(await handle_library_routes(ctx))
                    self.assertEqual(srv.responses.pop()[0], 400)

                    # 8. 正常关联 -> 200 + 持久化 + 广播 + 重算角色
                    ctx = _make_ctx(srv, "POST", f"/api/creators/{tw_cid}/link-config", body={"source": "twitter"})
                    self.assertTrue(await handle_library_routes(ctx))
                    st, res = srv.responses.pop()
                    self.assertEqual(st, 200)
                    self.assertTrue(res["ok"] and res["changed"] and not res["already_linked"])
                    self.assertEqual(res["folder_role"], "target_list")
                    self.assertEqual(res["folder_role_label"], "目标列表")
                    self.assertTrue(res["in_target_list"])
                    self.assertFalse(res["can_link_to_config"])
                    self.assertEqual(tw_plugin.save_count, 1)
                    event_types = [e["type"] for e in srv.events]
                    self.assertIn("plugin_updated", event_types)
                    self.assertIn("library_updated", event_types)

                    # 9. 再次调用幂等 -> already_linked=True，不再 save_config
                    ctx = _make_ctx(srv, "POST", f"/api/creators/{tw_cid}/link-config", qs={"source": ["twitter"]})
                    self.assertTrue(await handle_library_routes(ctx))
                    st, res2 = srv.responses.pop()
                    self.assertEqual(st, 200)
                    self.assertTrue(res2["ok"] and not res2["changed"] and res2["already_linked"])
                    self.assertEqual(tw_plugin.save_count, 1)

                    # 10. annotate_creators_tree 同样不污染输入
                    raw_tree = {"twitter": [{"id": tw_cid, "source": "twitter", "handle": "unlinked_tw"}]}
                    ann_tree = annotate_creators_tree(raw_tree, pm)
                    self.assertEqual(ann_tree["twitter"][0]["folder_role"], "target_list")
                    self.assertNotIn("folder_role", raw_tree["twitter"][0])
                finally:
                    if srv._snapshot_refresh_task is not None and not srv._snapshot_refresh_task.done():
                        srv._snapshot_refresh_task.cancel()
                        try:
                            await srv._snapshot_refresh_task
                        except (asyncio.CancelledError, Exception):
                            pass
                    for db_obj in (tw_db, ht_db, lc_db):
                        try:
                            db_obj.close_all()
                        except Exception:
                            pass

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
