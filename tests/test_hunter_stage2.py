"""Stage 2 tests: Hunter plugin sessions, chat policy diff, pinned tags, routes, and .wasm MIME."""
from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.app_config import DEFAULT_APP_SETTINGS
from core.plugin_manager import PluginManager
import core.server  # noqa: F401 - ensures .wasm MIME registration runs

from plugins.hunter.session_store import (
    HunterSessionStore,
    clamp_run_constraints,
    normalize_policy,
)
from plugins.hunter.chat_service import (
    apply_policy_diff,
    run_hajimi_chat,
)


class TestHunterSessionStoreAndChat(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "hunter_sessions.db"
        self.store = HunterSessionStore(str(self.db_path))

    def tearDown(self) -> None:
        self.store.close_all()
        self._tmp.cleanup()

    def test_session_crud_and_messages(self) -> None:
        s1 = self.store.create_session(title="白毛测试")
        self.assertEqual(s1["title"], "白毛测试")
        self.assertEqual(s1["stats"]["mascot_state"], "waiting")

        updated = self.store.update_session(
            s1["id"],
            {
                "title": "银发红瞳",
                "policy": {
                    "positive_tags": ["silver_hair", "red_eyes"],
                    "pinned_tags": ["silver_hair"],
                    "run_constraints": {"target_keep_count": 30},
                },
            },
        )
        self.assertIsNotNone(updated)
        self.assertEqual(updated["title"], "银发红瞳")
        self.assertEqual(updated["policy"]["positive_tags"], ["silver_hair", "red_eyes"])
        self.assertEqual(updated["policy"]["pinned_tags"], ["silver_hair"])
        self.assertEqual(updated["policy"]["run_constraints"]["target_keep_count"], 30)

        msg = self.store.add_message(s1["id"], "user", "想要 #silver_hair #red_eyes")
        self.assertEqual(msg["role"], "user")
        msgs = self.store.list_messages(s1["id"])
        self.assertEqual(len(msgs), 1)

        listed = self.store.list_sessions()
        self.assertEqual(len(listed), 1)
        self.assertTrue(self.store.delete_session(s1["id"]))
        self.assertIsNone(self.store.get_session(s1["id"]))

    def test_pinned_tags_protection_and_clamping(self) -> None:
        policy = normalize_policy(
            {
                "positive_tags": ["silver_hair", "red_eyes"],
                "pinned_tags": ["silver_hair"],
                "negative_tags": [],
                "run_constraints": {"target_keep_count": 20},
            }
        )
        new_policy, diff = apply_policy_diff(
            policy,
            {
                "remove_positive_tags": ["silver_hair", "red_eyes"],
                "add_positive_tags": ["long_hair"],
                "add_negative_tags": ["mecha"],
                "run_constraints": {"target_keep_count": 999},
            },
        )
        # silver_hair is pinned so it MUST survive
        self.assertIn("silver_hair", new_policy["positive_tags"])
        self.assertNotIn("red_eyes", new_policy["positive_tags"])
        self.assertIn("long_hair", new_policy["positive_tags"])
        self.assertIn("mecha", new_policy["negative_tags"])
        self.assertEqual(diff.get("remove_positive_tags"), ["red_eyes"])
        # Clamped to fixed pending pool limit (30)
        self.assertEqual(new_policy["run_constraints"]["target_keep_count"], 30)
        self.assertNotIn("max_duration_sec", new_policy["run_constraints"])

    def test_offline_rule_chat_extracts_tags_and_limits(self) -> None:
        s = self.store.create_session(title="离线规则测试")
        deltas: list[str] = []

        async def _run():
            return await run_hajimi_chat(
                user_message="想要 #silver_hair #red_eyes，不要 #mecha，抓 25 张",
                history=[],
                current_policy=s["policy"],
                plugin_config={
                    "vlm": {"api_base": "", "api_key": "", "model": ""},
                    "budget": {"max_keep_per_run": 50},
                },
                on_delta=lambda chunk: deltas.append(chunk),
            )

        reply, new_policy, diff = asyncio.run(_run())
        self.assertTrue(len(reply) > 0)
        self.assertTrue(len(deltas) > 0)
        self.assertIn("silver_hair", new_policy["positive_tags"])
        self.assertIn("red_eyes", new_policy["positive_tags"])
        self.assertIn("mecha", new_policy["negative_tags"])
        # 对话不可修改待审池上限，恒定为 30
        self.assertEqual(new_policy["run_constraints"]["target_keep_count"], 30)
        self.assertNotIn("max_duration_sec", new_policy["run_constraints"])
        self.assertIn("add_positive_tags", diff)

    def test_clamp_run_constraints(self) -> None:
        clamped = clamp_run_constraints(
            {"target_keep_count": 500, "max_duration_sec": 99999},
        )
        self.assertEqual(clamped["target_keep_count"], 30)
        self.assertNotIn("max_duration_sec", clamped)


class TestHunterPluginDiscoveryAndRuntime(unittest.TestCase):
    def test_wasm_mime_and_ui_state_defaults(self) -> None:
        mime, _ = mimetypes.guess_type("rive.wasm")
        self.assertEqual(mime, "application/wasm")
        ui_state = DEFAULT_APP_SETTINGS["ui_state"]
        self.assertIn("active_hunter_session_id", ui_state)
        self.assertIn("hunter_expanded", ui_state)
        self.assertNotIn("hajimi_expanded", ui_state)

    def test_migration_017_cleanup_hajimi_expanded(self) -> None:
        import importlib

        mod = importlib.import_module("tools.migrations.017_cleanup_hajimi_expanded")
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            data_dir.mkdir(parents=True)
            cfg_path = data_dir / "app_settings.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "ui_state": {
                            "hunter_expanded": True,
                            "hajimi_expanded": False,
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            res1 = mod.migrate(td)
            self.assertTrue(res1["cleaned"])
            self.assertFalse(res1["skipped"])
            self.assertTrue(res1["backup_dir"] and os.path.isdir(res1["backup_dir"]))
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertIn("hunter_expanded", saved["ui_state"])
            self.assertNotIn("hajimi_expanded", saved["ui_state"])

            res2 = mod.migrate(td)
            self.assertFalse(res2["cleaned"])
            self.assertTrue(res2["skipped"])
            self.assertIsNone(res2["backup_dir"])

    def test_hunter_plugin_loaded_and_stub_lifecycle(self) -> None:
        events: list[tuple[str, str, dict]] = []

        def _on_event(plugin, inst, data: dict) -> None:
            events.append((plugin.id, inst.instance_id, data))

        pm = PluginManager(str(ROOT / "plugins"), None, None)
        hunter = pm.get_plugin("hunter")
        self.assertIsNotNone(hunter)
        self.assertEqual(hunter.manifest.get("name"), "哈基米")
        self.assertEqual(hunter.manifest.get("short_name"), "哈基米")
        self.assertEqual(hunter.manifest.get("library_tree_label"), "猎物")
        self.assertNotIn("subnav_labels", hunter.manifest)
        self.assertTrue(hunter.manifest.get("supports_subnav"))
        self.assertTrue(hunter.manifest.get("hide_generic_controls"))

        pm.register_event_handler("hunt_mascot_state", _on_event)

        async def _run():
            try:
                st = await pm.start_plugin(
                    "hunter",
                    mode="once",
                    instance_id="test_sess_stage2",
                    extra_args=["--session-id", "test_sess_stage2"],
                )
                self.assertEqual(st.get("state"), "running")

                deadline = time.time() + 5.0
                while time.time() < deadline and not any(
                    e[1] == "test_sess_stage2" and e[2].get("mascot_state") == "hunting"
                    for e in events
                ):
                    await asyncio.sleep(0.1)

                self.assertTrue(
                    any(
                        e[1] == "test_sess_stage2" and e[2].get("mascot_state") == "hunting"
                        for e in events
                    ),
                    f"Expected hunting mascot event, got: {events}",
                )

                await pm.send_command("hunter", "PAUSE", instance_id="test_sess_stage2")
                deadline = time.time() + 3.0
                while time.time() < deadline and not any(
                    e[1] == "test_sess_stage2" and e[2].get("mascot_state") == "paused"
                    for e in events
                ):
                    await asyncio.sleep(0.1)
                self.assertTrue(
                    any(
                        e[1] == "test_sess_stage2" and e[2].get("mascot_state") == "paused"
                        for e in events
                    ),
                    f"Expected paused mascot event, got: {events}",
                )
            finally:
                await pm.stop_plugin("hunter", instance_id="test_sess_stage2")
                await pm.shutdown_all()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
