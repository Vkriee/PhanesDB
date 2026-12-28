"""通用 5 级内容过滤与青少年模式后端底座单元测试（配置、迁移 034、谓词模块、索引、Hub 传播与路由双向一致性）。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import tempfile
import unittest
from unittest import mock

from core import app_config
from core.db import MultiSourceDatabaseHub
from core.db.database import MediaDatabase
from core.db.rating_filter import (
    ALL_CONTENT_FILTER_RATINGS,
    RATED_CONTENT_FILTER_LEVELS,
    TEEN_MODE_ALLOWED_RATINGS,
    TEEN_MODE_ALLOWED_SQL,
    TEEN_MODE_RATING_INDEX,
    is_rating_allowed,
    is_rating_allowed_in_teen_mode,
    normalize_content_filter_ratings,
    rating_filter_exists_clause,
    rating_filter_join_and_where,
    rating_filter_rating_expr_clause,
    resolve_effective_allowed_ratings,
    teen_mode_exists_clause,
    teen_mode_join_clause,
    teen_mode_rating_expr_clause,
)
from core.routes.system import handle_system_routes
from tools.migrations import runner as migration_runner


def _load_migration_034():
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "tools",
        "migrations",
        "034_teen_mode_default.py",
    )
    spec = importlib.util.spec_from_file_location("mig_034_teen_mode_default", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestContentFilterConfig(unittest.TestCase):
    def test_defaults_and_strict_normalization(self) -> None:
        defaults = app_config.get_default_app_settings()
        self.assertIs(defaults["preferences"]["teen_mode"], False)
        self.assertEqual(
            defaults["preferences"]["content_filter_ratings"],
            list(ALL_CONTENT_FILTER_RATINGS),
        )

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "app_settings.json")

            # 缺失文件回落默认
            loaded_missing = app_config.load_app_settings(cfg_path)
            self.assertIs(loaded_missing["preferences"]["teen_mode"], False)
            self.assertEqual(
                loaded_missing["preferences"]["content_filter_ratings"],
                list(ALL_CONTENT_FILTER_RATINGS),
            )

            # teen_mode=True 强制收敛 content_filter_ratings 为 ["all_ages"]（严格排除 r15）
            saved_true = app_config.save_app_settings(
                {"preferences": {"teen_mode": True, "content_filter_ratings": ["all_ages", "r15", "r18"]}},
                cfg_path,
            )
            self.assertIs(saved_true["preferences"]["teen_mode"], True)
            self.assertEqual(saved_true["preferences"]["content_filter_ratings"], ["all_ages"])
            reloaded_true = app_config.load_app_settings(cfg_path)
            self.assertIs(reloaded_true["preferences"]["teen_mode"], True)
            self.assertEqual(reloaded_true["preferences"]["content_filter_ratings"], ["all_ages"])

            # teen_mode=False 保留自定义子集与显式空集合
            saved_sub = app_config.save_app_settings(
                {"preferences": {"teen_mode": False, "content_filter_ratings": ["r18", "all_ages", "r18", "bad"]}},
                cfg_path,
            )
            self.assertEqual(saved_sub["preferences"]["content_filter_ratings"], ["all_ages", "r18"])

            saved_empty = app_config.save_app_settings(
                {"preferences": {"teen_mode": False, "content_filter_ratings": []}},
                cfg_path,
            )
            self.assertEqual(saved_empty["preferences"]["content_filter_ratings"], [])

            # 非法非 bool teen_mode 回落 False；非容器 ratings 回落全 5 项
            for bad_val in ("true", "false", "1", 1, 0, None, [], {}):
                with self.subTest(bad_val=bad_val):
                    saved = app_config.save_app_settings(
                        {"preferences": {"teen_mode": bad_val, "content_filter_ratings": bad_val}},
                        cfg_path,
                    )
                    self.assertIs(saved["preferences"]["teen_mode"], False)
                    if isinstance(bad_val, list):
                        self.assertEqual(saved["preferences"]["content_filter_ratings"], [])
                    else:
                        self.assertEqual(
                            saved["preferences"]["content_filter_ratings"],
                            list(ALL_CONTENT_FILTER_RATINGS),
                        )

                    with open(cfg_path, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    raw["preferences"]["teen_mode"] = bad_val
                    raw["preferences"]["content_filter_ratings"] = "invalid"
                    with open(cfg_path, "w", encoding="utf-8") as f:
                        json.dump(raw, f)
                    loaded = app_config.load_app_settings(cfg_path)
                    self.assertIs(loaded["preferences"]["teen_mode"], False)
                    self.assertEqual(
                        loaded["preferences"]["content_filter_ratings"],
                        list(ALL_CONTENT_FILTER_RATINGS),
                    )


class TestTeenModeMigration(unittest.TestCase):
    def test_discover_registers_034(self) -> None:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        names = [name for _, name, _ in migration_runner.discover_migrations(root)]
        self.assertIn("034_teen_mode_default", names)

    def test_migration_backup_and_idempotency(self) -> None:
        mig = _load_migration_034()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "data")
            os.makedirs(data_dir, exist_ok=True)
            settings_path = os.path.join(data_dir, "app_settings.json")
            with open(settings_path, "w", encoding="utf-8") as f:
                json.dump({"preferences": {"theme": "dark"}}, f)

            with mock.patch.object(
                migration_runner,
                "create_migration_backup",
                wraps=migration_runner.create_migration_backup,
            ) as backup_spy:
                res1 = mig.migrate(tmp)
                self.assertTrue(res1["migrated"])
                self.assertFalse(res1["skipped"])
                self.assertIsNotNone(res1["backup_dir"])
                self.assertTrue(os.path.isdir(res1["backup_dir"]))
                backup_spy.assert_called_once()

                with open(settings_path, "r", encoding="utf-8") as f:
                    after1 = json.load(f)
                self.assertEqual(after1["preferences"]["theme"], "dark")
                self.assertIs(after1["preferences"]["teen_mode"], False)
                self.assertEqual(
                    after1["preferences"]["content_filter_ratings"],
                    list(ALL_CONTENT_FILTER_RATINGS),
                )

                # 重复执行：幂等跳过且不再创建备份
                res2 = mig.migrate(tmp)
                self.assertFalse(res2["migrated"])
                self.assertTrue(res2["skipped"])
                self.assertEqual(res2["reason"], "already_migrated")
                self.assertIsNone(res2["backup_dir"])
                backup_spy.assert_called_once()

    def test_migration_converges_teen_mode_and_preserves_custom_ratings(self) -> None:
        mig = _load_migration_034()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "data")
            os.makedirs(data_dir, exist_ok=True)
            settings_path = os.path.join(data_dir, "app_settings.json")

            # 旧版已开启 teen_mode 但缺少 content_filter_ratings → 收敛为 ["all_ages"]
            with open(settings_path, "w", encoding="utf-8") as f:
                json.dump({"preferences": {"teen_mode": True}}, f)
            res_true = mig.migrate(tmp)
            self.assertTrue(res_true["migrated"])
            with open(settings_path, "r", encoding="utf-8") as f:
                data_true = json.load(f)
            self.assertIs(data_true["preferences"]["teen_mode"], True)
            self.assertEqual(data_true["preferences"]["content_filter_ratings"], ["all_ages"])

            # 再次执行跳过
            self.assertTrue(mig.migrate(tmp)["skipped"])

            # 旧版 teen_mode=True 且含 r15 → 严格收敛剔除 r15
            with open(settings_path, "w", encoding="utf-8") as f:
                json.dump({"preferences": {"teen_mode": True, "content_filter_ratings": ["all_ages", "r15"]}}, f)
            res_narrow = mig.migrate(tmp)
            self.assertTrue(res_narrow["migrated"])
            with open(settings_path, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f)["preferences"]["content_filter_ratings"], ["all_ages"])

            # 非 bool teen_mode 修复为 False 并补全 5 级
            with open(settings_path, "w", encoding="utf-8") as f:
                json.dump({"preferences": {"teen_mode": "yes"}}, f)
            res_fix = mig.migrate(tmp)
            self.assertTrue(res_fix["migrated"])
            with open(settings_path, "r", encoding="utf-8") as f:
                data_fix = json.load(f)
            self.assertIs(data_fix["preferences"]["teen_mode"], False)
            self.assertEqual(
                data_fix["preferences"]["content_filter_ratings"],
                list(ALL_CONTENT_FILTER_RATINGS),
            )

            # 合法自定义子集与显式空集合 → 幂等跳过原样保留
            for custom in (["all_ages", "r18"], []):
                with self.subTest(custom=custom):
                    with open(settings_path, "w", encoding="utf-8") as f:
                        json.dump({"preferences": {"teen_mode": False, "content_filter_ratings": custom}}, f)
                    res_custom = mig.migrate(tmp)
                    self.assertTrue(res_custom["skipped"])
                    with open(settings_path, "r", encoding="utf-8") as f:
                        self.assertEqual(json.load(f)["preferences"]["content_filter_ratings"], custom)

    def test_migration_fault_tolerance_missing_and_corrupt_json(self) -> None:
        mig = _load_migration_034()
        with tempfile.TemporaryDirectory() as tmp:
            res_missing = mig.migrate(tmp)
            self.assertTrue(res_missing["skipped"])
            self.assertEqual(res_missing["reason"], "no_settings_file")
            self.assertIsNone(res_missing["backup_dir"])

            data_dir = os.path.join(tmp, "data")
            os.makedirs(data_dir, exist_ok=True)
            settings_path = os.path.join(data_dir, "app_settings.json")
            with open(settings_path, "w", encoding="utf-8") as f:
                f.write("{broken json")

            res_bad = mig.migrate(tmp)
            self.assertTrue(res_bad["skipped"])
            self.assertEqual(res_bad["reason"], "invalid_settings_json")
            self.assertFalse(os.path.exists(migration_runner.migration_backups_dir(tmp)))


class TestRatingFilterModule(unittest.TestCase):
    def test_constants_and_normalize(self) -> None:
        self.assertEqual(ALL_CONTENT_FILTER_RATINGS, ("all_ages", "r15", "r18", "r18g", "unrated"))
        self.assertEqual(RATED_CONTENT_FILTER_LEVELS, ("all_ages", "r15", "r18", "r18g"))
        self.assertEqual(TEEN_MODE_ALLOWED_RATINGS, ("all_ages",))
        self.assertEqual(TEEN_MODE_ALLOWED_SQL, "('all_ages')")
        self.assertEqual(TEEN_MODE_RATING_INDEX, "idx_work_ai_summary_rating_work")

        # 规范顺序去重、大小写与空白容错
        self.assertEqual(
            normalize_content_filter_ratings([" UNRATED ", "R18", "all_ages", "r18", "invalid", 123, None]),
            ["all_ages", "r18", "unrated"],
        )
        # 显式空集合保留 []
        self.assertEqual(normalize_content_filter_ratings([]), [])
        self.assertEqual(normalize_content_filter_ratings(set()), [])
        self.assertEqual(normalize_content_filter_ratings(frozenset()), [])
        # 非容器或仅非法元素
        self.assertEqual(normalize_content_filter_ratings(["foo", "bar"]), [])
        for non_col in (None, "all_ages", 1, True, {"all_ages": True}):
            with self.subTest(non_col=non_col):
                self.assertEqual(normalize_content_filter_ratings(non_col), list(ALL_CONTENT_FILTER_RATINGS))

    def test_resolve_effective_allowed_ratings(self) -> None:
        # teen_mode=True 严格返回 frozenset({"all_ages"})（排除 r15）
        self.assertEqual(
            resolve_effective_allowed_ratings(True, list(ALL_CONTENT_FILTER_RATINGS)),
            frozenset({"all_ages"}),
        )
        self.assertEqual(
            resolve_effective_allowed_ratings(True, ["all_ages", "r15"]),
            frozenset({"all_ages"}),
        )
        # 全选 5 项返回 None（零 SQL 开销快路径）
        self.assertIsNone(resolve_effective_allowed_ratings(False, list(ALL_CONTENT_FILTER_RATINGS)))
        self.assertIsNone(resolve_effective_allowed_ratings(False, None))
        # 非 bool 真值不误触发 teen_mode
        self.assertIsNone(resolve_effective_allowed_ratings("true", list(ALL_CONTENT_FILTER_RATINGS)))  # type: ignore[arg-type]
        # 子集与显式空集
        self.assertEqual(resolve_effective_allowed_ratings(False, ["r15", "unrated"]), frozenset({"r15", "unrated"}))
        self.assertEqual(resolve_effective_allowed_ratings(False, []), frozenset())

    def test_is_rating_allowed_and_teen_shims(self) -> None:
        # None 全放行，空集全拦截
        for lvl in ("all_ages", "r15", "r18", "r18g", "unrated", "", None, "unknown"):
            self.assertTrue(is_rating_allowed(lvl, None))
            self.assertFalse(is_rating_allowed(lvl, frozenset()))

        # 含 unrated
        allow_with_unrated = frozenset({"all_ages", "unrated"})
        self.assertTrue(is_rating_allowed("all_ages", allow_with_unrated))
        self.assertTrue(is_rating_allowed(" ALL_AGES ", allow_with_unrated))
        self.assertTrue(is_rating_allowed("unrated", allow_with_unrated))
        self.assertTrue(is_rating_allowed("", allow_with_unrated))
        self.assertTrue(is_rating_allowed(None, allow_with_unrated))
        self.assertTrue(is_rating_allowed("unknown", allow_with_unrated))
        self.assertFalse(is_rating_allowed("r15", allow_with_unrated))
        self.assertFalse(is_rating_allowed("r18", allow_with_unrated))
        self.assertFalse(is_rating_allowed("r18g", allow_with_unrated))

        # 兼容 shim：严格仅允许 all_ages，排除 r15
        for val in ("all_ages", "ALL_AGES", " all_ages "):
            self.assertTrue(is_rating_allowed_in_teen_mode(val))
        for val in ("r15", "R15", " r15 ", "r18", "r18g", "unrated", "", None, 1, True):
            with self.subTest(blocked_in_teen=val):
                self.assertFalse(is_rating_allowed_in_teen_mode(val))  # type: ignore[arg-type]

    def test_sql_clauses_all_four_branches(self) -> None:
        # 1) None（全选 5 项，零 SQL 开销）
        self.assertEqual(rating_filter_exists_clause(None), "")
        self.assertEqual(rating_filter_join_and_where(None), ("", ""))
        self.assertEqual(rating_filter_rating_expr_clause(None), "")

        # 2) 空集（全拦截）
        self.assertEqual(rating_filter_exists_clause(frozenset()), "1 = 0")
        self.assertEqual(rating_filter_join_and_where(frozenset()), ("", "1 = 0"))
        self.assertEqual(rating_filter_rating_expr_clause(frozenset()), "1 = 0")

        # 3) 不含 unrated（白名单 EXISTS / INNER JOIN）
        no_unrated = frozenset({"all_ages", "r15"})
        self.assertEqual(
            rating_filter_exists_clause(no_unrated),
            "EXISTS (SELECT 1 FROM work_ai_summary was_rf WHERE was_rf.work_id = w.id AND was_rf.rating_level IN ('all_ages', 'r15'))",
        )
        self.assertEqual(
            rating_filter_join_and_where(no_unrated, "t.work_id", alias="rf"),
            (
                "INNER JOIN work_ai_summary rf ON rf.work_id = t.work_id AND rf.rating_level IN ('all_ages', 'r15')",
                "",
            ),
        )
        self.assertEqual(
            rating_filter_rating_expr_clause(no_unrated, "s.rating_level"),
            "s.rating_level IN ('all_ages', 'r15')",
        )

        # 4) 含 unrated（NOT EXISTS 排除 + NULL 放行）
        with_unrated = frozenset({"all_ages", "r15", "unrated"})
        self.assertEqual(
            rating_filter_exists_clause(with_unrated, "works.id"),
            "NOT EXISTS (SELECT 1 FROM work_ai_summary was_rf WHERE was_rf.work_id = works.id AND was_rf.rating_level IN ('r18', 'r18g'))",
        )
        self.assertEqual(
            rating_filter_join_and_where(with_unrated, "w.id", alias="rf"),
            (
                "",
                "NOT EXISTS (SELECT 1 FROM work_ai_summary rf WHERE rf.work_id = w.id AND rf.rating_level IN ('r18', 'r18g'))",
            ),
        )
        self.assertEqual(
            rating_filter_rating_expr_clause(with_unrated),
            "(was.rating_level IS NULL OR was.rating_level NOT IN ('r18', 'r18g'))",
        )

        # 含 unrated 且包含全部 4 个已打标级别 → 等价无过滤
        all_five = frozenset(ALL_CONTENT_FILTER_RATINGS)
        self.assertEqual(rating_filter_exists_clause(all_five), "")
        self.assertEqual(rating_filter_join_and_where(all_five), ("", ""))
        self.assertEqual(rating_filter_rating_expr_clause(all_five), "")

        # 兼容 shim 精确 SQL 形态（仅 all_ages，排除 r15）
        self.assertEqual(
            teen_mode_exists_clause(),
            "EXISTS (SELECT 1 FROM work_ai_summary was_rf WHERE was_rf.work_id = w.id AND was_rf.rating_level IN ('all_ages'))",
        )
        self.assertEqual(
            teen_mode_join_clause("t.work_id", alias="tm"),
            "INNER JOIN work_ai_summary tm ON tm.work_id = t.work_id AND tm.rating_level IN ('all_ages')",
        )
        self.assertEqual(
            teen_mode_rating_expr_clause("s.rating_level"),
            "s.rating_level IN ('all_ages')",
        )


class TestAllowedRatingsRuntimeHubAndIndex(unittest.TestCase):
    def test_index_exists_and_hub_propagation_invalidates_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub = MultiSourceDatabaseHub()
            try:
                db1 = hub.register_db("twitter", os.path.join(tmp, "tw.db"))
                self.assertIsNone(hub.get_allowed_ratings())
                self.assertIsNone(db1.get_allowed_ratings())

                # 校验幂等覆盖索引存在且可被查询计划利用
                conn = db1._get_conn()
                idx_rows = conn.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name='work_ai_summary'"
                ).fetchall()
                idx_names = {r["name"] for r in idx_rows}
                self.assertIn(TEEN_MODE_RATING_INDEX, idx_names)

                join_sql, _ = rating_filter_join_and_where(frozenset({"all_ages"}), "w.id")
                plan_join = " | ".join(
                    str(r[3])
                    for r in conn.execute(f"EXPLAIN QUERY PLAN SELECT w.id FROM works w {join_sql}").fetchall()
                )
                self.assertNotIn("SCAN was_rf", plan_join)

                # 填充模拟缓存，验证切换时清空，不变时不误清
                db1._summary_cache["twitter"] = {"works": 10}
                db1._media_path_cache[(1, 0)] = {"path": "a.jpg"}
                epoch_before = db1._summary_cache_epoch

                target = frozenset({"all_ages"})
                self.assertTrue(hub.set_allowed_ratings(target))
                self.assertEqual(hub.get_allowed_ratings(), target)
                self.assertEqual(db1.get_allowed_ratings(), target)
                self.assertEqual(db1._summary_cache, {})
                self.assertEqual(len(db1._media_path_cache), 0)
                self.assertGreater(db1._summary_cache_epoch, epoch_before)

                db1._summary_cache["twitter"] = {"works": 5}
                db1._media_path_cache[(2, 0)] = {"path": "b.jpg"}
                epoch_same = db1._summary_cache_epoch
                self.assertFalse(hub.set_allowed_ratings(frozenset({"all_ages"})))
                self.assertEqual(db1._summary_cache, {"twitter": {"works": 5}})
                self.assertEqual(len(db1._media_path_cache), 1)
                self.assertEqual(db1._summary_cache_epoch, epoch_same)

                # 全选 5 项传入时自动归一化为 None
                self.assertTrue(hub.set_allowed_ratings(frozenset(ALL_CONTENT_FILTER_RATINGS)))
                self.assertIsNone(hub.get_allowed_ratings())
                self.assertIsNone(db1.get_allowed_ratings())

                # 重新设为子集并验证新建/外部注册子库自动同步
                subset = frozenset({"all_ages", "r15", "unrated"})
                self.assertTrue(hub.set_allowed_ratings(subset))
                db2 = hub.register_db("pixiv", os.path.join(tmp, "px.db"))
                self.assertEqual(db2.get_allowed_ratings(), subset)

                external_db = MediaDatabase(os.path.join(tmp, "eh.db"))
                try:
                    self.assertIsNone(external_db.get_allowed_ratings())
                    hub.register_db("ehentai", external_db)
                    self.assertEqual(external_db.get_allowed_ratings(), subset)

                    # 清空为 None 时同步全部子库并再次清缓存
                    db2._summary_cache["pixiv"] = {"works": 3}
                    db2._media_path_cache[(3, 0)] = {"path": "c.jpg"}
                    self.assertTrue(hub.set_allowed_ratings(None))
                    self.assertIsNone(db1.get_allowed_ratings())
                    self.assertIsNone(db2.get_allowed_ratings())
                    self.assertIsNone(external_db.get_allowed_ratings())
                    self.assertEqual(db2._summary_cache, {})
                    self.assertEqual(len(db2._media_path_cache), 0)
                finally:
                    external_db.close_all()
            finally:
                hub.close_all()


class _FakeServer:
    def __init__(self, initial_settings: dict) -> None:
        self.settings = initial_settings
        self.db = MultiSourceDatabaseHub()
        self.events: list[dict] = []
        self.invalidated = 0
        self.refreshed: list[float] = []

    def broadcast_sync(self, event: dict) -> None:
        self.events.append(event)

    def invalidate_bootstrap_snapshot(self) -> None:
        self.invalidated += 1

    def schedule_bootstrap_snapshot_refresh(self, *, delay_sec: float = 1.5) -> None:
        self.refreshed.append(delay_sec)


class _FakeContext:
    def __init__(self, server: _FakeServer, method: str, path: str, body: dict | None = None) -> None:
        self.server = server
        self.method = method
        self.path = path
        self._body = body or {}
        self.response: dict | None = None

    def json_body(self) -> dict:
        return self._body

    async def send_json(self, payload: dict, status: int = 200) -> None:
        self.response = payload


class TestContentFilterSystemRoute(unittest.TestCase):
    def test_settings_post_bidirectional_consistency_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "app_settings.json")
            srv = _FakeServer(app_config.load_app_settings(cfg_path))
            try:
                with (
                    mock.patch("core.routes.system.update_app_settings", lambda p: app_config.update_app_settings(p, cfg_path)),
                    mock.patch("core.routes.system.reset_app_settings", lambda: app_config.reset_app_settings(cfg_path)),
                    mock.patch("core.routes.system.set_autostart_enabled", lambda v: bool(v)),
                ):
                    # 1) 显式 teen_mode=True → 强制 content_filter_ratings=['all_ages']，runtime=frozenset({'all_ages'})
                    ctx_on = _FakeContext(srv, "POST", "/api/settings", {"preferences": {"teen_mode": True}})
                    handled = asyncio.run(handle_system_routes(ctx_on))  # type: ignore[arg-type]
                    self.assertTrue(handled)
                    self.assertEqual(srv.db.get_allowed_ratings(), frozenset({"all_ages"}))
                    self.assertIs(srv.settings["preferences"]["teen_mode"], True)
                    self.assertEqual(srv.settings["preferences"]["content_filter_ratings"], ["all_ages"])
                    self.assertEqual(srv.invalidated, 1)
                    self.assertEqual(srv.refreshed, [0.0])

                    # 2) 同时传 teen_mode=True 与非 ['all_ages'] ratings → 以 teen_mode=True 为准强制 ['all_ages']
                    ctx_conflict = _FakeContext(
                        srv,
                        "POST",
                        "/api/settings",
                        {"preferences": {"teen_mode": True, "content_filter_ratings": ["all_ages", "r15", "r18"]}},
                    )
                    asyncio.run(handle_system_routes(ctx_conflict))  # type: ignore[arg-type]
                    self.assertIs(srv.settings["preferences"]["teen_mode"], True)
                    self.assertEqual(srv.settings["preferences"]["content_filter_ratings"], ["all_ages"])
                    self.assertEqual(srv.db.get_allowed_ratings(), frozenset({"all_ages"}))
                    self.assertEqual(srv.invalidated, 1)  # 生效集合未变

                    # 3) 修改无关偏好不触发快照失效/刷新
                    ctx_theme = _FakeContext(srv, "POST", "/api/settings", {"preferences": {"theme": "light"}})
                    asyncio.run(handle_system_routes(ctx_theme))  # type: ignore[arg-type]
                    self.assertEqual(srv.db.get_allowed_ratings(), frozenset({"all_ages"}))
                    self.assertEqual(srv.invalidated, 1)
                    self.assertEqual(srv.refreshed, [0.0])

                    # 4) 传入 content_filter_ratings=['all_ages'] 且不传 teen_mode → 保持 teen_mode=True
                    ctx_same = _FakeContext(
                        srv,
                        "POST",
                        "/api/settings",
                        {"preferences": {"content_filter_ratings": ["all_ages"]}},
                    )
                    asyncio.run(handle_system_routes(ctx_same))  # type: ignore[arg-type]
                    self.assertIs(srv.settings["preferences"]["teen_mode"], True)
                    self.assertEqual(srv.settings["preferences"]["content_filter_ratings"], ["all_ages"])
                    self.assertEqual(srv.invalidated, 1)

                    # 5) 传入非 ['all_ages'] 集合且未显式传 teen_mode=True → 自动置 teen_mode=False
                    ctx_expand = _FakeContext(
                        srv,
                        "POST",
                        "/api/settings",
                        {"preferences": {"content_filter_ratings": ["all_ages", "r15", "unrated"]}},
                    )
                    asyncio.run(handle_system_routes(ctx_expand))  # type: ignore[arg-type]
                    self.assertIs(srv.settings["preferences"]["teen_mode"], False)
                    self.assertEqual(
                        srv.settings["preferences"]["content_filter_ratings"],
                        ["all_ages", "r15", "unrated"],
                    )
                    self.assertEqual(srv.db.get_allowed_ratings(), frozenset({"all_ages", "r15", "unrated"}))
                    self.assertEqual(srv.invalidated, 2)
                    self.assertEqual(srv.refreshed, [0.0, 0.0])

                    # 6) 显式空集合 []
                    ctx_empty = _FakeContext(
                        srv,
                        "POST",
                        "/api/settings",
                        {"preferences": {"content_filter_ratings": []}},
                    )
                    asyncio.run(handle_system_routes(ctx_empty))  # type: ignore[arg-type]
                    self.assertIs(srv.settings["preferences"]["teen_mode"], False)
                    self.assertEqual(srv.settings["preferences"]["content_filter_ratings"], [])
                    self.assertEqual(srv.db.get_allowed_ratings(), frozenset())
                    self.assertEqual(srv.invalidated, 3)

                    # 7) 全选 5 项 → runtime=None（零 SQL 开销）
                    ctx_all = _FakeContext(
                        srv,
                        "POST",
                        "/api/settings",
                        {"preferences": {"content_filter_ratings": list(ALL_CONTENT_FILTER_RATINGS)}},
                    )
                    asyncio.run(handle_system_routes(ctx_all))  # type: ignore[arg-type]
                    self.assertIsNone(srv.db.get_allowed_ratings())
                    self.assertEqual(srv.invalidated, 4)

                    # 8) 重置前先收窄到 all_ages，再验证 /api/settings/reset 恢复 None 并刷新快照
                    asyncio.run(handle_system_routes(_FakeContext(srv, "POST", "/api/settings", {"preferences": {"teen_mode": True}})))  # type: ignore[arg-type]
                    self.assertEqual(srv.db.get_allowed_ratings(), frozenset({"all_ages"}))
                    self.assertEqual(srv.invalidated, 5)

                    ctx_reset = _FakeContext(srv, "POST", "/api/settings/reset")
                    asyncio.run(handle_system_routes(ctx_reset))  # type: ignore[arg-type]
                    self.assertIsNone(srv.db.get_allowed_ratings())
                    self.assertIs(srv.settings["preferences"]["teen_mode"], False)
                    self.assertEqual(
                        srv.settings["preferences"]["content_filter_ratings"],
                        list(ALL_CONTENT_FILTER_RATINGS),
                    )
                    self.assertEqual(srv.invalidated, 6)
                    self.assertEqual(srv.refreshed, [0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
            finally:
                srv.db.close_all()

    def test_disable_teen_mode_keeps_all_ages_across_subsequent_pref_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "app_settings.json")
            srv = _FakeServer(app_config.load_app_settings(cfg_path))
            try:
                with (
                    mock.patch("core.routes.system.update_app_settings", lambda p: app_config.update_app_settings(p, cfg_path)),
                    mock.patch("core.routes.system.reset_app_settings", lambda: app_config.reset_app_settings(cfg_path)),
                    mock.patch("core.routes.system.set_autostart_enabled", lambda v: bool(v)),
                ):
                    # 1) 开启 teen_mode=True 收敛为 ["all_ages"]
                    ctx_on = _FakeContext(srv, "POST", "/api/settings", {"preferences": {"teen_mode": True}})
                    asyncio.run(handle_system_routes(ctx_on))  # type: ignore[arg-type]
                    self.assertIs(srv.settings["preferences"]["teen_mode"], True)
                    self.assertEqual(srv.settings["preferences"]["content_filter_ratings"], ["all_ages"])
                    self.assertEqual(srv.db.get_allowed_ratings(), frozenset({"all_ages"}))

                    # 2) 关闭 teen_mode=False 同时保持 content_filter_ratings=["all_ages"]
                    ctx_off = _FakeContext(
                        srv,
                        "POST",
                        "/api/settings",
                        {"preferences": {"teen_mode": False, "content_filter_ratings": ["all_ages"]}},
                    )
                    asyncio.run(handle_system_routes(ctx_off))  # type: ignore[arg-type]
                    self.assertIs(srv.settings["preferences"]["teen_mode"], False)
                    self.assertEqual(srv.settings["preferences"]["content_filter_ratings"], ["all_ages"])
                    self.assertEqual(srv.db.get_allowed_ratings(), frozenset({"all_ages"}))
                    self.assertEqual(srv.invalidated, 1)  # 生效集合仍为 all_ages，无多余失效

                    # 3) 修改无关偏好（如 font_scale），验证内存、运行时与落盘读取均稳定不变
                    ctx_font = _FakeContext(
                        srv,
                        "POST",
                        "/api/settings",
                        {"preferences": {"font_scale": 1.2}},
                    )
                    asyncio.run(handle_system_routes(ctx_font))  # type: ignore[arg-type]
                    self.assertEqual(srv.settings["preferences"]["font_scale"], 1.2)
                    self.assertIs(srv.settings["preferences"]["teen_mode"], False)
                    self.assertEqual(srv.settings["preferences"]["content_filter_ratings"], ["all_ages"])
                    self.assertEqual(srv.db.get_allowed_ratings(), frozenset({"all_ages"}))

                    reloaded = app_config.load_app_settings(cfg_path)
                    self.assertIs(reloaded["preferences"]["teen_mode"], False)
                    self.assertEqual(reloaded["preferences"]["content_filter_ratings"], ["all_ages"])
                    self.assertEqual(reloaded["preferences"]["font_scale"], 1.2)
            finally:
                srv.db.close_all()


if __name__ == "__main__":
    unittest.main()
