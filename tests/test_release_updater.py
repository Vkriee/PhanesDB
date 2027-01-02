"""离线单元测试：覆盖正式版更新元信息、GitHub 检查器、ETag 缓存与原子更新回滚保护。"""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error
import zipfile

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
  sys.path.insert(0, str(PROJECT_ROOT))

from core import release_meta, release_updater, updater  # noqa: E402
from tools import apply_release_update, apply_update  # noqa: E402


def _write_text(path: Path, content: str) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(content, encoding="utf-8")


def _sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest().lower()


def _make_patch_zip(
  zip_path: Path,
  *,
  version: str = "1.2.2",
  repo: str = "example/public-app",
  python_version: str = "3.14",
  files: dict[str, bytes] | None = None,
  manifest_override: list[str] | None = None,
  extra_entries: list[tuple[str, bytes, int]] | None = None,
) -> str:
  payload_files = files if files is not None else {
    "app_host.py": b"VERSION = 2\n",
    "requirements.txt": b"websockets>=14.0\n",
    "ui/dist/index.html": b"<html>v1.2.2</html>",
    "ui/dist/assets/new.js": b"console.log('new')",
    "host/PhanesDBHost.exe": b"host-v2",
    "host/phanesdb.ico": b"ico-v2",
    "PhanesDB.exe": b"launcher-v2",
  }
  manifest_files = sorted(manifest_override if manifest_override is not None else list(payload_files.keys()))
  rel_info = {
    "channel": "release",
    "version": version,
    "tag": f"v{version}",
    "commit": "deadbeef",
    "repo": repo,
    "python_version": python_version,
    "built_at": 1735800000,
    "assets": {"full": f"PhanesDB-v{version}-full.zip", "patch": f"PhanesDB-v{version}-patch.zip"},
  }
  manifest_obj = {"version": version, "tag": f"v{version}", "files": manifest_files}
  zip_path.parent.mkdir(parents=True, exist_ok=True)
  with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for rel, content in payload_files.items():
      zf.writestr(f"PhanesDB/{rel}", content)
    zf.writestr("PhanesDB/release.json", json.dumps(rel_info, ensure_ascii=False))
    zf.writestr("PhanesDB/release_manifest.json", json.dumps(manifest_obj, ensure_ascii=False))
    for arcname, content, ext_attr in extra_entries or []:
      zi = zipfile.ZipInfo(arcname)
      zi.external_attr = ext_attr
      zf.writestr(zi, content)
  return _sha256_bytes(zip_path.read_bytes())


class TestReleaseMeta(unittest.TestCase):
  def test_version_comparison_and_url_validation(self) -> None:
    self.assertTrue(release_meta.is_newer_version("v1.2.2", "1.2.1"))
    self.assertTrue(release_meta.is_newer_version("v1.3.0", "v1.2.9"))
    self.assertFalse(release_meta.is_newer_version("v1.2.1", "1.2.1"))
    self.assertFalse(release_meta.is_newer_version("v1.2.0", "1.2.1"))
    self.assertTrue(release_meta.is_newer_version("v1.2.2", "1.2.2-rc.1"))
    self.assertTrue(release_meta.is_allowed_github_url("https://api.github.com/repos/example/app/releases/latest"))
    self.assertTrue(release_meta.is_allowed_github_url("https://objects.githubusercontent.com/pkg.zip"))
    self.assertFalse(release_meta.is_allowed_github_url("http://api.github.com/repos/example/app/releases/latest"))
    self.assertFalse(release_meta.is_allowed_github_url("https://evil.example/pkg.zip"))
    self.assertEqual(
      release_meta.extract_github_repo_from_url("https://github.com/example/public-app.git"),
      "example/public-app",
    )
    self.assertEqual(
      release_meta.extract_github_repo_from_url("git@github.com:example/public-app.git"),
      "example/public-app",
    )
    self.assertFalse(release_meta.is_valid_github_repo("../evil"))

  def test_protected_and_safe_path_guards(self) -> None:
    self.assertFalse(release_meta.is_safe_rel_path("../secret.py"))
    self.assertFalse(release_meta.is_safe_rel_path("C:/Windows/cmd.exe"))
    self.assertFalse(release_meta.is_safe_rel_path("/etc/passwd"))
    self.assertTrue(release_meta.is_protected_rel_path("data/app_settings.json"))
    self.assertTrue(release_meta.is_protected_rel_path("plugins/twitter/config.json"))
    self.assertTrue(release_meta.is_protected_rel_path("plugins/pixiv/data/pixiv.db"))
    self.assertTrue(release_meta.is_protected_rel_path(".venv/Scripts/python.exe"))
    self.assertTrue(release_meta.is_protected_rel_path(".git/config"))
    self.assertFalse(release_meta.is_protected_rel_path("ui/dist/index.html"))
    self.assertFalse(release_meta.is_protected_rel_path("core/updater.py"))


class _FakeResponse:
  def __init__(self, body: bytes, *, status: int = 200, headers: dict[str, str] | None = None) -> None:
    self._buf = io.BytesIO(body)
    self.status = status
    self.headers = headers or {}

  def read(self, amt: int = -1) -> bytes:
    return self._buf.read(amt)

  def __enter__(self) -> "_FakeResponse":
    return self

  def __exit__(self, *_exc: object) -> bool:
    return False


class TestReleaseUpdaterChecker(unittest.TestCase):
  def _init_release_root(self, root: Path, *, version: str = "1.2.1", py_ver: str = "3.14") -> None:
    _write_text(
      root / "release.json",
      json.dumps(
        {
          "channel": "release",
          "version": version,
          "tag": f"v{version}",
          "commit": "1111111",
          "repo": "example/public-app",
          "python_version": py_ver,
        }
      ),
    )

  def test_check_update_supports_etag_304_and_python_mismatch(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      self._init_release_root(root, version="1.2.1", py_ver="3.14")
      api_payload = {
        "tag_name": "v1.2.2",
        "name": "v1.2.2",
        "body": "Release v1.2.2\n- 修复界面更新流程\n- 新增双包打包",
        "html_url": "https://github.com/example/public-app/releases/tag/v1.2.2",
        "assets": [
          {
            "name": "PhanesDB-v1.2.2-patch.zip",
            "size": 12345,
            "browser_download_url": "https://github.com/example/public-app/releases/download/v1.2.2/PhanesDB-v1.2.2-patch.zip",
          },
          {
            "name": "SHA256SUMS.txt",
            "size": 128,
            "browser_download_url": "https://github.com/example/public-app/releases/download/v1.2.2/SHA256SUMS.txt",
          },
          {
            "name": "release-meta.json",
            "size": 256,
            "browser_download_url": "https://github.com/example/public-app/releases/download/v1.2.2/release-meta.json",
          },
        ],
      }
      meta_payload = {"version": "1.2.2", "tag": "v1.2.2", "python_version": "3.14"}

      def _fake_open(req, timeout=10.0):  # noqa: ANN001
        if req.full_url.endswith("release-meta.json"):
          return _FakeResponse(json.dumps(meta_payload).encode("utf-8"))
        if req.get_header("If-none-match") == '"etag-1"':
          return _FakeResponse(b"", status=304)
        return _FakeResponse(json.dumps(api_payload).encode("utf-8"), headers={"ETag": '"etag-1"'})

      fake_opener = mock.Mock()
      fake_opener.open.side_effect = _fake_open
      etag_cache: dict[str, object] = {}

      with mock.patch.object(release_updater, "build_github_opener", return_value=fake_opener):
        st1 = release_updater.check_release_update_sync(str(root), etag_cache=etag_cache)
        self.assertTrue(st1["has_update"])
        self.assertEqual(st1["update_mode"], "release")
        self.assertTrue(st1["can_update"])
        self.assertFalse(st1["requires_full_package"])
        self.assertEqual(st1["remote_tag"], "v1.2.2")
        self.assertEqual(len(st1["release_notes"]), 3)

        st2 = release_updater.check_release_update_sync(str(root), etag_cache=etag_cache)
        self.assertTrue(st2["has_update"])
        self.assertEqual(st2["remote_tag"], "v1.2.2")

        # Fault: Python 次版本升级 → 引导下载完整包而非直接热更新
        meta_payload["python_version"] = "3.15"
        etag_cache.clear()
        st3 = release_updater.check_release_update_sync(str(root), etag_cache=etag_cache)
        self.assertTrue(st3["has_update"])
        self.assertTrue(st3["requires_full_package"])
        self.assertFalse(st3["can_update"])

  def test_rate_limit_403_and_redirect_whitelist(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      self._init_release_root(root)
      http_err = urllib.error.HTTPError(
        url="https://api.github.com/repos/example/public-app/releases/latest",
        code=403,
        msg="Forbidden",
        hdrs={"X-RateLimit-Remaining": "0"},  # type: ignore[arg-type]
        fp=io.BytesIO(b"{}"),
      )
      fake_opener = mock.Mock()
      fake_opener.open.side_effect = http_err
      with mock.patch.object(release_updater, "build_github_opener", return_value=fake_opener):
        st = release_updater.check_release_update_sync(str(root))
      http_err.close()
      self.assertIn("限流", st["error"])

      handler = release_updater._SafeGithubRedirectHandler()
      req = mock.Mock()
      with self.assertRaisesRegex(ValueError, "非受信任"):
        handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/evil.zip")

  def test_launch_helper_allows_release_mode_without_git(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      self._init_release_root(root)
      _write_text(root / "tools" / "apply_update.py", "pass\n")
      with mock.patch.object(updater.subprocess, "Popen") as popen_mock:
        res = updater.launch_apply_update_helper(str(root), wait_pid=1234)
      self.assertTrue(res["ok"])
      self.assertEqual(res["update_mode"], "release")
      popen_mock.assert_called_once()


class TestApplyReleaseUpdate(unittest.TestCase):
  def _init_installed_v1(self, root: Path) -> None:
    _write_text(root / "app_host.py", "VERSION = 1\n")
    _write_text(root / "old_removed.py", "OLD = True\n")
    _write_text(root / "requirements.txt", "websockets>=14.0\n")
    _write_text(root / "ui/dist/index.html", "<html>v1.2.1</html>")
    _write_text(root / "ui/dist/assets/stale.js", "stale")
    _write_text(root / "host/PhanesDBHost.exe", "host-v1")
    _write_text(root / "host/phanesdb.ico", "ico-v1")
    _write_text(root / "PhanesDB.exe", "launcher-v1")
    # 受保护用户数据与依赖环境
    _write_text(root / "data/app_settings.json", '{"keep": true}')
    _write_text(root / "plugins/twitter/config.json", '{"cookie": "keep"}')
    _write_text(root / "plugins/twitter/data/twitter.db", "db-keep")
    _write_text(root / ".venv/Scripts/python.exe", "venv-keep")
    _write_text(
      root / "release.json",
      json.dumps(
        {
          "channel": "release",
          "version": "1.2.1",
          "tag": "v1.2.1",
          "commit": "1111111",
          "repo": "example/public-app",
          "python_version": "3.14",
        }
      ),
    )
    _write_text(
      root / "release_manifest.json",
      json.dumps(
        {
          "version": "1.2.1",
          "tag": "v1.2.1",
          "files": [
            "app_host.py",
            "old_removed.py",
            "requirements.txt",
            "ui/dist/index.html",
            "ui/dist/assets/stale.js",
            "host/PhanesDBHost.exe",
            "host/phanesdb.ico",
            "PhanesDB.exe",
            "data/app_settings.json",  # 模拟恶意旧清单也绝不能删除用户数据
          ],
        }
      ),
    )

  def test_verify_extract_blocks_bad_hash_traversal_symlink_protected_and_py_mismatch(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      base = Path(td)
      good_zip = base / "good.zip"
      good_hash = _make_patch_zip(good_zip)

      # Fault 1: SHA-256 不匹配
      with self.assertRaisesRegex(RuntimeError, "SHA-256"):
        apply_release_update.verify_and_extract_patch_zip(
          good_zip, base / "s1", expected_sha256="0" * 64, expected_repo="example/public-app", local_python_minor="3.14"
        )

      # Fault 2: Python 次版本不兼容
      with self.assertRaisesRegex(RuntimeError, "Python 3.14"):
        apply_release_update.verify_and_extract_patch_zip(
          good_zip, base / "s2", expected_sha256=good_hash, expected_repo="example/public-app", local_python_minor="3.15"
        )

      # Fault 3: zip-slip 路径穿越
      slip_zip = base / "slip.zip"
      slip_hash = _make_patch_zip(slip_zip, extra_entries=[("PhanesDB/../../evil.txt", b"x", 0)])
      with self.assertRaisesRegex(RuntimeError, "不安全路径"):
        apply_release_update.verify_and_extract_patch_zip(
          slip_zip, base / "s3", expected_sha256=slip_hash, expected_repo="example/public-app", local_python_minor="3.14"
        )

      # Fault 4: 符号链接条目
      sym_zip = base / "sym.zip"
      sym_hash = _make_patch_zip(sym_zip, extra_entries=[("PhanesDB/link.py", b"target", stat.S_IFLNK << 16)])
      with self.assertRaisesRegex(RuntimeError, "符号链接"):
        apply_release_update.verify_and_extract_patch_zip(
          sym_zip, base / "s4", expected_sha256=sym_hash, expected_repo="example/public-app", local_python_minor="3.14"
        )

      # Fault 5: 试图覆盖用户数据路径
      prot_zip = base / "prot.zip"
      prot_hash = _make_patch_zip(prot_zip, extra_entries=[("PhanesDB/data/app_settings.json", b"{}", 0)])
      with self.assertRaisesRegex(RuntimeError, "受保护路径"):
        apply_release_update.verify_and_extract_patch_zip(
          prot_zip, base / "s5", expected_sha256=prot_hash, expected_repo="example/public-app", local_python_minor="3.14"
        )

  def test_apply_staged_release_swaps_ui_cleans_obsolete_preserves_data_and_rolls_back(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      base = Path(td)
      root = base / "app"
      self._init_installed_v1(root)
      patch_zip = base / "patch.zip"
      patch_hash = _make_patch_zip(patch_zip, version="1.2.2")

      # Fault: 中途替换失败时完整回滚
      staging_fail = base / "staging_fail"
      ext_fail = apply_release_update.verify_and_extract_patch_zip(
        patch_zip, staging_fail, expected_sha256=patch_hash, expected_repo="example/public-app", local_python_minor="3.14"
      )

      def _boom(rel: str) -> None:
        if rel == "requirements.txt":
          raise OSError("disk full")

      with self.assertRaisesRegex(OSError, "disk full"):
        apply_release_update.apply_staged_release(
          root, staging_fail,
          old_manifest=release_meta.load_release_manifest(str(root)),
          new_manifest=ext_fail["manifest_files"],
          backup_dir=base / "bak_fail",
          before_commit_hook=_boom,
        )
      self.assertEqual((root / "app_host.py").read_text(encoding="utf-8"), "VERSION = 1\n")
      self.assertEqual((root / "ui/dist/index.html").read_text(encoding="utf-8"), "<html>v1.2.1</html>")
      self.assertTrue((root / "ui/dist/assets/stale.js").is_file())
      self.assertTrue((root / "old_removed.py").is_file())
      self.assertEqual(json.loads((root / "release.json").read_text(encoding="utf-8"))["version"], "1.2.1")

      # 正常应用：ui/dist 整目录替换、清理旧文件、严守受保护数据
      staging_ok = base / "staging_ok"
      ext_ok = apply_release_update.verify_and_extract_patch_zip(
        patch_zip, staging_ok, expected_sha256=patch_hash, expected_repo="example/public-app", local_python_minor="3.14"
      )
      res = apply_release_update.apply_staged_release(
        root, staging_ok,
        old_manifest=release_meta.load_release_manifest(str(root)),
        new_manifest=ext_ok["manifest_files"],
        backup_dir=base / "bak_ok",
      )
      self.assertEqual(res["deleted_count"], 1)
      self.assertEqual((root / "app_host.py").read_text(encoding="utf-8"), "VERSION = 2\n")
      self.assertEqual((root / "ui/dist/index.html").read_text(encoding="utf-8"), "<html>v1.2.2</html>")
      self.assertFalse((root / "ui/dist/assets/stale.js").exists())
      self.assertTrue((root / "ui/dist/assets/new.js").is_file())
      self.assertFalse((root / "old_removed.py").exists())
      self.assertEqual((root / "data/app_settings.json").read_text(encoding="utf-8"), '{"keep": true}')
      self.assertEqual((root / "plugins/twitter/config.json").read_text(encoding="utf-8"), '{"cookie": "keep"}')
      self.assertEqual((root / "plugins/twitter/data/twitter.db").read_text(encoding="utf-8"), "db-keep")
      self.assertEqual((root / ".venv/Scripts/python.exe").read_text(encoding="utf-8"), "venv-keep")
      self.assertEqual(json.loads((root / "release.json").read_text(encoding="utf-8"))["version"], "1.2.2")

  def test_apply_update_dispatches_to_release_pipeline_without_git_or_npm(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      self._init_installed_v1(root)
      patch_zip = root / "_src_patch.zip"
      patch_hash = _make_patch_zip(patch_zip, version="1.2.2")
      patch_bytes = patch_zip.read_bytes()
      sums_bytes = f"{patch_hash}  PhanesDB-v1.2.2-patch.zip\n".encode("utf-8")
      bundle = {
        "not_modified": False,
        "remote_tag": "v1.2.2",
        "remote_version": "1.2.2",
        "release_url": "https://github.com/example/public-app/releases/tag/v1.2.2",
        "requires_full_package": False,
        "assets": {
          "patch_name": "PhanesDB-v1.2.2-patch.zip",
          "patch_url": "https://github.com/example/public-app/releases/download/v1.2.2/PhanesDB-v1.2.2-patch.zip",
          "checksums_url": "https://github.com/example/public-app/releases/download/v1.2.2/SHA256SUMS.txt",
        },
      }
      fake_opener = mock.Mock()
      fake_opener.open.side_effect = lambda req, timeout=30.0: (
        _FakeResponse(sums_bytes, headers={"Content-Length": str(len(sums_bytes))})
        if req.full_url.endswith("SHA256SUMS.txt")
        else _FakeResponse(patch_bytes, headers={"Content-Length": str(len(patch_bytes))})
      )
      with (
        mock.patch.object(apply_release_update, "fetch_latest_release_bundle", return_value=bundle),
        mock.patch.object(apply_release_update, "build_github_opener", return_value=fake_opener),
        mock.patch("tools.bootstrap.check_environment_ready", return_value={"missing": []}),
        mock.patch("tools.bootstrap.sync_python_requirements", side_effect=AssertionError("requirements 未变不应重装依赖")),
        mock.patch("tools.bootstrap.ensure_frontend_built", side_effect=AssertionError("绝不应调用 npm build")),
        mock.patch("tools.bootstrap.compile_host_executable", side_effect=AssertionError("绝不应重编宿主")),
        mock.patch("tools.bootstrap.refresh_autostart_if_enabled"),
        mock.patch("tools.bootstrap.save_bootstrap_stamp"),
        mock.patch("tools.migrations.runner.run_pending_migrations", return_value={"applied": []}),
      ):
        ver = apply_update._run_update_pipeline(str(root), 0, "release", os.path.join(str(root), "u.log"), echo_stdout=False)
      self.assertEqual(ver, "v1.2.2")
      self.assertEqual((root / "app_host.py").read_text(encoding="utf-8"), "VERSION = 2\n")
      self.assertEqual((root / "data/app_settings.json").read_text(encoding="utf-8"), '{"keep": true}')


if __name__ == "__main__":
  unittest.main()
