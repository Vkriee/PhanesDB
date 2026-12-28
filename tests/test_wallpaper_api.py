"""动态壁纸配置规范化、媒体流防 LFI 与文件选择路由离线单测。"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from core.app_config import (
    WALLPAPER_ALLOWED_EXTS,
    WALLPAPER_IMAGE_EXTS,
    WALLPAPER_VIDEO_EXTS,
    _normalize_preferences,
    get_default_app_settings,
    infer_wallpaper_media_kind,
    normalize_wallpaper_config,
)
from core.routes import dispatch_api_request
from core.routes.wallpaper import _pick_file_sync, handle_wallpaper_routes


class _FakeContext:
    def __init__(
        self,
        *,
        method: str,
        path: str,
        settings: dict | None = None,
        qs: dict[str, list[str]] | None = None,
        body: dict | None = None,
    ) -> None:
        self.server = SimpleNamespace(settings=settings or {})
        self.method = method
        self.path = path
        self.qs = qs or {}
        self.headers: dict[str, str] = {}
        self.body_bytes = json.dumps(body or {}).encode("utf-8") if body is not None else b""
        self.json_calls: list[tuple[object, int]] = []
        self.stream_calls: list[dict[str, object]] = []

    def q_str(self, key: str, default: str = "") -> str:
        vals = self.qs.get(key)
        return vals[0] if vals else default

    def json_body(self) -> dict:
        if not self.body_bytes:
            return {}
        return json.loads(self.body_bytes.decode("utf-8"))

    async def send_json(self, payload: object, *, status: int = 200) -> None:
        self.json_calls.append((payload, status))

    async def stream_file(
        self,
        file_path: str,
        *,
        head_only: bool = False,
        cache_control: str = "public, max-age=31536000",
    ) -> None:
        self.stream_calls.append(
            {
                "file_path": file_path,
                "head_only": head_only,
                "cache_control": cache_control,
            }
        )


class WallpaperConfigTests(unittest.TestCase):
    def test_default_app_settings_contains_layout_and_wallpaper(self) -> None:
        prefs = get_default_app_settings()["preferences"]
        self.assertEqual(prefs["ui_layout"], "spatial")
        self.assertEqual(
            prefs["wallpaper"],
            {
                "enabled": True,
                "mode": "aurora",
                "media_path": "",
                "media_kind": "image",
                "dim_opacity": 0.45,
                "blur_px": 0,
                "playback_rate": 1.0,
                "muted": True,
                "pause_when_hidden": True,
            },
        )
        self.assertEqual(WALLPAPER_ALLOWED_EXTS, WALLPAPER_IMAGE_EXTS | WALLPAPER_VIDEO_EXTS)

    def test_normalize_preferences_ui_layout(self) -> None:
        self.assertEqual(_normalize_preferences({"ui_layout": "classic"})["ui_layout"], "classic")
        self.assertEqual(_normalize_preferences({"ui_layout": "spatial"})["ui_layout"], "spatial")
        self.assertEqual(_normalize_preferences({"ui_layout": "invalid"})["ui_layout"], "spatial")
        self.assertEqual(_normalize_preferences({})["ui_layout"], "spatial")

    def test_normalize_wallpaper_config_clamping_and_fallbacks(self) -> None:
        self.assertEqual(
            normalize_wallpaper_config(None),
            {
                "enabled": True,
                "mode": "aurora",
                "media_path": "",
                "media_kind": "image",
                "dim_opacity": 0.45,
                "blur_px": 0,
                "playback_rate": 1.0,
                "muted": True,
                "pause_when_hidden": True,
            },
        )

        # Out-of-range values clamped
        clamped = normalize_wallpaper_config(
            {
                "mode": "MEDIA",
                "dim_opacity": 1.5,
                "blur_px": 99,
                "playback_rate": 0.05,
                "enabled": "false",
                "muted": "0",
                "pause_when_hidden": "no",
            }
        )
        self.assertEqual(clamped["mode"], "media")
        self.assertEqual(clamped["dim_opacity"], 0.92)
        self.assertEqual(clamped["blur_px"], 40)
        self.assertEqual(clamped["playback_rate"], 0.25)
        self.assertFalse(clamped["enabled"])
        self.assertFalse(clamped["muted"])
        self.assertFalse(clamped["pause_when_hidden"])

        # NaN / invalid numeric / invalid mode / invalid bool strings fall back to defaults
        fallback = normalize_wallpaper_config(
            {
                "mode": "broken",
                "dim_opacity": float("nan"),
                "blur_px": "abc",
                "playback_rate": float("nan"),
                "enabled": "maybe",
                "muted": "unknown",
                "pause_when_hidden": object(),
            }
        )
        self.assertEqual(fallback["mode"], "aurora")
        self.assertEqual(fallback["dim_opacity"], 0.45)
        self.assertEqual(fallback["blur_px"], 0)
        self.assertEqual(fallback["playback_rate"], 1.0)
        self.assertTrue(fallback["enabled"])
        self.assertTrue(fallback["muted"])
        self.assertTrue(fallback["pause_when_hidden"])

        # Lower bounds and upper playback_rate bound
        bounds = normalize_wallpaper_config(
            {"mode": "none", "dim_opacity": -1.0, "blur_px": -5, "playback_rate": 5.0}
        )
        self.assertEqual(bounds["mode"], "none")
        self.assertEqual(bounds["dim_opacity"], 0.0)
        self.assertEqual(bounds["blur_px"], 0)
        self.assertEqual(bounds["playback_rate"], 2.0)

    def test_normalize_wallpaper_config_non_finite_fallbacks(self) -> None:
        cases = (
            float("inf"),
            float("-inf"),
            float("nan"),
            "Infinity",
            "-Infinity",
            "inf",
            "-inf",
            "nan",
        )
        for bad in cases:
            with self.subTest(bad=bad):
                cfg = normalize_wallpaper_config(
                    {"dim_opacity": bad, "blur_px": bad, "playback_rate": bad}
                )
                self.assertEqual(cfg["dim_opacity"], 0.45)
                self.assertEqual(cfg["blur_px"], 0)
                self.assertEqual(cfg["playback_rate"], 1.0)

    def test_infer_and_media_kind_priority(self) -> None:
        self.assertEqual(infer_wallpaper_media_kind("C:/wall/clip.MP4"), "video")
        self.assertEqual(infer_wallpaper_media_kind("C:/wall/pic.WebP"), "image")
        self.assertEqual(infer_wallpaper_media_kind("C:/wall/note.txt"), "")

        vid = normalize_wallpaper_config({"media_path": "a/b.webm", "media_kind": "image"})
        self.assertEqual(vid["media_kind"], "video")

        img = normalize_wallpaper_config({"media_path": "a/b.avif", "media_kind": "video"})
        self.assertEqual(img["media_kind"], "image")

        kept = normalize_wallpaper_config({"media_path": "", "media_kind": "video"})
        self.assertEqual(kept["media_kind"], "video")

        defaulted = normalize_wallpaper_config({"media_path": "", "media_kind": "audio"})
        self.assertEqual(defaulted["media_kind"], "image")


class WallpaperRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_media_empty_path_returns_404(self) -> None:
        ctx = _FakeContext(
            method="GET",
            path="/api/wallpaper/media",
            settings={"preferences": {"wallpaper": {"media_path": ""}}},
        )
        handled = await handle_wallpaper_routes(ctx)
        self.assertTrue(handled)
        self.assertEqual(ctx.json_calls, [({"ok": False, "error": "wallpaper_file_not_found"}, 404)])
        self.assertEqual(ctx.stream_calls, [])

    async def test_media_ignores_query_path_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            injected = os.path.join(tmp, "secret.png")
            with open(injected, "wb") as f:
                f.write(b"fake")

            ctx_empty = _FakeContext(
                method="GET",
                path="/api/wallpaper/media",
                qs={"path": [injected]},
                settings={"preferences": {"wallpaper": {"media_path": ""}}},
            )
            await handle_wallpaper_routes(ctx_empty)
            self.assertEqual(
                ctx_empty.json_calls, [({"ok": False, "error": "wallpaper_file_not_found"}, 404)]
            )
            self.assertEqual(ctx_empty.stream_calls, [])

            allowed = os.path.join(tmp, "bg.png")
            with open(allowed, "wb") as f:
                f.write(b"pngdata")

            ctx_cfg = _FakeContext(
                method="GET",
                path="/api/wallpaper/media",
                qs={"path": [injected]},
                settings={"preferences": {"wallpaper": {"media_path": allowed}}},
            )
            await handle_wallpaper_routes(ctx_cfg)
            self.assertEqual(
                ctx_cfg.stream_calls,
                [
                    {
                        "file_path": os.path.abspath(allowed),
                        "head_only": False,
                        "cache_control": "no-cache",
                    }
                ],
            )

    async def test_media_unsupported_extension_returns_403(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("notes.txt", "library.db"):
                bad = os.path.join(tmp, name)
                with open(bad, "wb") as f:
                    f.write(b"nope")
                ctx = _FakeContext(
                    method="GET",
                    path="/api/wallpaper/media",
                    settings={"preferences": {"wallpaper": {"media_path": bad}}},
                )
                await handle_wallpaper_routes(ctx)
                self.assertEqual(
                    ctx.json_calls,
                    [({"ok": False, "error": "unsupported_wallpaper_media_type"}, 403)],
                )
                self.assertEqual(ctx.stream_calls, [])

    async def test_media_missing_file_returns_404(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "missing.mp4")
            ctx = _FakeContext(
                method="GET",
                path="/api/wallpaper/media",
                settings={"preferences": {"wallpaper": {"media_path": missing}}},
            )
            await handle_wallpaper_routes(ctx)
            self.assertEqual(
                ctx.json_calls, [({"ok": False, "error": "wallpaper_file_not_found"}, 404)]
            )

    async def test_media_valid_image_get_and_video_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img_path = os.path.join(tmp, "hero.jpg")
            vid_path = os.path.join(tmp, "loop.mp4")
            with open(img_path, "wb") as f:
                f.write(b"img")
            with open(vid_path, "wb") as f:
                f.write(b"vid")

            ctx_get = _FakeContext(
                method="GET",
                path="/api/wallpaper/media",
                settings={"preferences": {"wallpaper": {"media_path": img_path}}},
            )
            self.assertTrue(await dispatch_api_request(ctx_get))
            self.assertEqual(
                ctx_get.stream_calls,
                [
                    {
                        "file_path": os.path.abspath(img_path),
                        "head_only": False,
                        "cache_control": "no-cache",
                    }
                ],
            )

            ctx_head = _FakeContext(
                method="HEAD",
                path="/api/wallpaper/media",
                settings={"preferences": {"wallpaper": {"media_path": vid_path}}},
            )
            self.assertTrue(await dispatch_api_request(ctx_head))
            self.assertEqual(
                ctx_head.stream_calls,
                [
                    {
                        "file_path": os.path.abspath(vid_path),
                        "head_only": True,
                        "cache_control": "no-cache",
                    }
                ],
            )

    async def test_pick_file_video_image_and_cancelled(self) -> None:
        cases = [
            ("C:\\walls\\night.mp4", "video", False),
            ("C:\\walls\\sky.png", "image", False),
            ("", "", True),
        ]
        for chosen, expected_kind, expected_cancelled in cases:
            ctx = _FakeContext(
                method="POST",
                path="/api/system/pick-file",
                body={"title": "Pick", "kind": "wallpaper"},
            )
            with mock.patch("core.routes.wallpaper.asyncio.to_thread", new=mock.AsyncMock(return_value=chosen)):
                handled = await dispatch_api_request(ctx)
            self.assertTrue(handled)
            self.assertEqual(
                ctx.json_calls,
                [
                    (
                        {
                            "ok": True,
                            "path": chosen,
                            "media_kind": expected_kind,
                            "cancelled": expected_cancelled,
                        },
                        200,
                    )
                ],
            )

    def test_pick_file_sync_falls_back_to_powershell_and_escapes_quotes(self) -> None:
        fake_proc = SimpleNamespace(stdout="C:\\walls\\it's.mp4\r\n")
        with (
            mock.patch.dict(sys.modules, {"tkinter": None}),
            mock.patch("core.routes.wallpaper.subprocess.run", return_value=fake_proc) as run_mock,
        ):
            selected = _pick_file_sync("", "User's Wallpaper", "wallpaper")
        self.assertEqual(selected, "C:\\walls\\it's.mp4")
        run_mock.assert_called_once()
        args, kwargs = run_mock.call_args
        cmd = args[0]
        self.assertEqual(cmd[:4], ["powershell", "-NoProfile", "-STA", "-Command"])
        self.assertIn("'User''s Wallpaper'", cmd[4])
        self.assertIn("System.Windows.Forms.OpenFileDialog", cmd[4])
        self.assertEqual(kwargs["encoding"], "utf-8")
        self.assertEqual(kwargs["timeout"], 180)
        self.assertEqual(kwargs["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))

    async def test_pick_file_powershell_timeout_returns_cancelled(self) -> None:
        ctx = _FakeContext(
            method="POST",
            path="/api/system/pick-file",
            body={"title": "Pick", "kind": "wallpaper"},
        )
        with (
            mock.patch.dict(sys.modules, {"tkinter": None}),
            mock.patch(
                "core.routes.wallpaper.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="powershell", timeout=180),
            ) as run_mock,
        ):
            handled = await dispatch_api_request(ctx)
        self.assertTrue(handled)
        run_mock.assert_called_once()
        self.assertEqual(
            run_mock.call_args.kwargs["creationflags"],
            getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(
            ctx.json_calls,
            [
                (
                    {
                        "ok": True,
                        "path": "",
                        "media_kind": "",
                        "cancelled": True,
                    },
                    200,
                )
            ],
        )


if __name__ == "__main__":
    unittest.main()
