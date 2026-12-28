# @role: ai_tagging 默认配置与归一化逻辑单元测试

from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.app_config import (
    DEFAULT_APP_SETTINGS,
    _normalize_ai_tagging,
    get_default_app_settings,
    load_app_settings,
    update_app_settings,
)
from core.routes.system import handle_system_routes


class TestAiTaggingConfig(unittest.TestCase):
    def test_defaults(self) -> None:
        for cfg in (DEFAULT_APP_SETTINGS["ai_tagging"], get_default_app_settings()["ai_tagging"], _normalize_ai_tagging(None)):
            self.assertEqual(cfg["pacing_mode"], "balanced")
            self.assertEqual(cfg["tag_language"], "zh")
            self.assertIs(cfg["auto_tag_on_ingest"], False)
            self.assertIs(cfg["fp16_enabled"], False)
            self.assertEqual(cfg["ai_venv_path"], ".venv")

    def test_valid_values_normalized(self) -> None:
        for mode in ("eco", "balanced", "fast", "max"):
            res = _normalize_ai_tagging({"pacing_mode": mode})
            self.assertEqual(res["pacing_mode"], mode)

        res = _normalize_ai_tagging(
            {
                "pacing_mode": "  MAX ",
                "tag_language": " EN ",
                "auto_tag_on_ingest": True,
                "ai_venv_path": "custom_venv",
            }
        )
        self.assertEqual(res["pacing_mode"], "max")
        self.assertEqual(res["tag_language"], "en")
        self.assertIs(res["auto_tag_on_ingest"], True)
        self.assertEqual(res["ai_venv_path"], "custom_venv")

        res_zh = _normalize_ai_tagging({"tag_language": "ZH", "auto_tag_on_ingest": False})
        self.assertEqual(res_zh["tag_language"], "zh")
        self.assertIs(res_zh["auto_tag_on_ingest"], False)

        for truthy in (True, "true", "TRUE", "1", "yes", "on", 1):
            self.assertIs(_normalize_ai_tagging({"fp16_enabled": truthy})["fp16_enabled"], True)
        for falsy in (False, "false", "FALSE", "0", "no", "off", 0):
            self.assertIs(_normalize_ai_tagging({"fp16_enabled": falsy})["fp16_enabled"], False)

    def test_invalid_values_fallback(self) -> None:
        for bad_mode in ("", None, "turbo", "ultra", 123, ["max"]):
            res = _normalize_ai_tagging({"pacing_mode": bad_mode})
            self.assertEqual(res["pacing_mode"], "balanced")

        for bad_lang in ("", None, "jp", "fr", "zh-cn", 42):
            res = _normalize_ai_tagging({"tag_language": bad_lang})
            self.assertEqual(res["tag_language"], "zh")

        for bad_flag in (None, "invalid", "false", "0", {}, []):
            res = _normalize_ai_tagging({"auto_tag_on_ingest": bad_flag})
            self.assertIs(res["auto_tag_on_ingest"], False)
            res_fp16 = _normalize_ai_tagging({"fp16_enabled": bad_flag})
            self.assertIs(res_fp16["fp16_enabled"], False)

    def test_legacy_config_missing_new_fields(self) -> None:
        legacy_payload = {
            "ai_tagging": {
                "ai_venv_path": ".venv",
                "models_dir": "data/ai_models",
                "pacing_mode": "fast",
                "active_wd_model": "wd-eva02-large-v3",
                "active_face_model": "buffalo_l",
                "tag_thresholds": {"general": 0.4, "character": 0.8},
                "questionable_as_r18": True,
            }
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "app_settings.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(legacy_payload, f)
            loaded = load_app_settings(cfg_path)

        ai = loaded["ai_tagging"]
        self.assertEqual(ai["pacing_mode"], "fast")
        self.assertEqual(ai["tag_language"], "zh")
        self.assertIs(ai["auto_tag_on_ingest"], False)
        self.assertIs(ai["fp16_enabled"], False)
        self.assertEqual(ai["ai_venv_path"], ".venv")
        self.assertIs(ai["questionable_as_r18"], True)
        self.assertEqual(ai["tag_thresholds"]["general"], 0.4)
        self.assertEqual(ai["tag_thresholds"]["character"], 0.8)


class TestAiTaggingSettingsRoute(unittest.IsolatedAsyncioTestCase):
    async def test_api_settings_syncs_fp16_enabled_to_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "app_settings.json")
            worker = SimpleNamespace(update_runtime_config=AsyncMock(return_value=True))
            broadcasts: list[dict] = []
            srv = SimpleNamespace(
                settings=get_default_app_settings(),
                project_root=tmpdir,
                ai_worker_client=worker,
                broadcast_sync=broadcasts.append,
                db=SimpleNamespace(),
            )
            responses: list[tuple[int, dict]] = []

            async def _send_json(payload, status: int = 200) -> None:
                responses.append((status, payload))

            with patch(
                "core.routes.system.update_app_settings",
                side_effect=lambda patch_data: update_app_settings(patch_data, path=cfg_path),
            ):
                ctx_on = SimpleNamespace(
                    server=srv,
                    path="/api/settings",
                    method="POST",
                    json_body=lambda: {"ai_tagging": {"fp16_enabled": True}},
                    send_json=_send_json,
                )
                self.assertTrue(await handle_system_routes(ctx_on))
                worker.update_runtime_config.assert_awaited_once()
                self.assertIs(worker.update_runtime_config.await_args.kwargs["fp16_enabled"], True)
                self.assertIs(load_app_settings(cfg_path)["ai_tagging"]["fp16_enabled"], True)

                worker.update_runtime_config.reset_mock()
                ctx_off = SimpleNamespace(
                    server=srv,
                    path="/api/settings",
                    method="POST",
                    json_body=lambda: {"ai_tagging": {"fp16_enabled": False}},
                    send_json=_send_json,
                )
                self.assertTrue(await handle_system_routes(ctx_off))
                worker.update_runtime_config.assert_awaited_once()
                self.assertIs(worker.update_runtime_config.await_args.kwargs["fp16_enabled"], False)
                self.assertIs(load_app_settings(cfg_path)["ai_tagging"]["fp16_enabled"], False)


if __name__ == "__main__":
    unittest.main()
