"""离线单元测试：覆盖正式版双包打包器、零 Git 自检、代理镜像源切换与更新对齐代理透传。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
  sys.path.insert(0, str(PROJECT_ROOT))

from core.release_meta import parse_sha256sums  # noqa: E402
from tools import apply_update, bootstrap, bootstrap_helpers, build_release, build_release_verify  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
  proc = subprocess.run(
    ["git", *args],
    cwd=str(cwd),
    capture_output=True,
    text=True,
    encoding="utf-8",
    errors="replace",
    check=False,
  )
  if proc.returncode != 0:
    raise AssertionError(f"git {' '.join(args)} failed:\n{proc.stderr or proc.stdout}")
  return proc.stdout.strip()


def _write_text(path: Path, content: str) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(content, encoding="utf-8")


class TestBuildReleaseHelpers(unittest.TestCase):
  def test_parse_export_ignore_patterns_preserves_dotfiles_and_unicode(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      _write_text(
        root / ".gitattributes",
        "\n".join(
          [
            "# comment line",
            "",
            "预览/ export-ignore",
            "./.agents/ export-ignore",
            "tests/ -export-ignore",
            "docs/ text export-ignore",
            "notes.dev.md export-ignore",
            "预览/ export-ignore",
          ]
        ),
      )
      self.assertEqual(
        build_release.parse_export_ignore_patterns(root),
        ["预览/", ".agents/", "docs/", "notes.dev.md"],
      )

  def test_check_forbidden_arcnames_catches_sensitive_git_and_venv_in_patch(self) -> None:
    names = [
      "PhanesDB/app_host.py",
      "PhanesDB/data/app_settings.json",
      "PhanesDB/plugins/twitter/config.json",
      "PhanesDB/plugins/pixiv/data/pixiv.db",
      "PhanesDB/host/abc_PhanesDBHost.exe",
      "PhanesDB/.venv/pyvenv.cfg",
      "PhanesDB/.git/config",
      "PhanesDB/core/foo.pyc",
      "PhanesDB/预览/home.png",
      "PhanesDB/notes.dev.md",
      "PhanesDB/../escape.txt",
      "OtherRoot/evil.txt",
    ]
    bad = build_release._check_forbidden_arcnames(names, "PhanesDB", ["预览/", "notes.dev.md"], forbid_venv=False)
    self.assertEqual(len(bad), 11)
    bad_patch = build_release._check_forbidden_arcnames(
      ["PhanesDB/app_host.py", "PhanesDB/.venv/Scripts/python.exe"],
      "PhanesDB",
      [],
      forbid_venv=True,
    )
    self.assertEqual(len(bad_patch), 1)
    self.assertIn(".venv", bad_patch[0])

  def test_check_source_repo_validates_dirty_repo_and_prebuilt(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      repo = Path(td) / "repo"
      repo.mkdir()
      _git(repo, "init", "-b", "main")
      _git(repo, "config", "user.name", "Tester")
      _git(repo, "config", "user.email", "tester@example.invalid")
      for rel in build_release._REQUIRED_PREBUILT_RELS:
        if rel not in ("ui/dist/index.html", "host/PhanesDBHost.exe", "host/phanesdb.ico"):
          _write_text(repo / rel, "ok\n")
      _git(repo, "add", ".")
      _git(repo, "commit", "-m", "init")

      # Fault 1: 缺少预构建产物
      with self.assertRaisesRegex(RuntimeError, "缺少必备运行文件"):
        build_release.check_source_repo(repo, "git", version="v1.2.2", repo="example/public-app")

      _write_text(repo / "ui/dist/index.html", "<html></html>")
      _write_text(repo / "host/PhanesDBHost.exe", "exe")
      _write_text(repo / "host/phanesdb.ico", "ico")

      # Fault 2: 缺少有效公开仓库标识
      with self.assertRaisesRegex(RuntimeError, "公开分发仓库"):
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": ""}, clear=False):
          build_release.check_source_repo(repo, "git", version="v1.2.2", repo=None)

      # Fault 3: 工作区脏改动被拦截
      _write_text(repo / "app_host.py", "changed\n")
      with self.assertRaisesRegex(RuntimeError, "未提交改动"):
        build_release.check_source_repo(repo, "git", version="v1.2.2", repo="example/public-app")

  def test_is_portable_tcl_library_handles_tcl8_and_tcl9_zipfs(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      venv = Path(td) / ".venv"
      tk_inside = venv / "DLLs" / "_tkinter.pyd"
      tk_inside.parent.mkdir(parents=True, exist_ok=True)
      tk_inside.write_bytes(b"")
      tcl_inside = venv / "tcl" / "tcl8.6"
      tcl_inside.mkdir(parents=True, exist_ok=True)
      outside_dir = Path(td) / "sys_python"
      tk_outside = outside_dir / "DLLs" / "_tkinter.pyd"
      tk_outside.parent.mkdir(parents=True, exist_ok=True)
      tk_outside.write_bytes(b"")
      expected = os.path.normcase(os.path.realpath(str(venv)))

      self.assertTrue(build_release_verify._is_portable_tcl_library(str(tcl_inside), str(tk_inside), expected))
      self.assertTrue(build_release_verify._is_portable_tcl_library("//zipfs:/lib/tcl/tcl_library", str(tk_inside), expected))
      self.assertFalse(build_release_verify._is_portable_tcl_library(str(outside_dir), str(tk_inside), expected))
      self.assertFalse(build_release_verify._is_portable_tcl_library("//zipfs:/lib/tcl/tcl_library", str(tk_outside), expected))


class TestBootstrapMirrorsAndApplyUpdateProxy(unittest.TestCase):
  def test_resolve_pip_index_candidates_branches(self) -> None:
    self.assertEqual(
      bootstrap_helpers.resolve_pip_index_candidates(None),
      [("默认源", None), ("官方 PyPI", bootstrap_helpers.OFFICIAL_PYPI_INDEX)],
    )
    no_proxy_cands = bootstrap_helpers.resolve_pip_index_candidates({"NO_PROXY": "*", "PATH": "x"})
    self.assertEqual(
      [url for _, url in no_proxy_cands],
      [
        "https://pypi.tuna.tsinghua.edu.cn/simple",
        "https://mirrors.aliyun.com/pypi/simple/",
        "https://pypi.org/simple",
      ],
    )
    proxy_cands = bootstrap_helpers.resolve_pip_index_candidates({"HTTPS_PROXY": "http://127.0.0.1:7890"})
    self.assertEqual(
      [url for _, url in proxy_cands],
      [
        "https://pypi.org/simple",
        "https://pypi.tuna.tsinghua.edu.cn/simple",
        "https://mirrors.aliyun.com/pypi/simple/",
      ],
    )

  def test_pip_install_falls_back_tsinghua_to_aliyun_without_proxy(self) -> None:
    calls: list[list[str]] = []

    def _fake_run(cmd, cwd, log_cb=None, env=None):  # noqa: ANN001
      calls.append(list(cmd))
      if "tsinghua" in " ".join(cmd):
        raise RuntimeError("tsinghua timeout")
      return ""

    with mock.patch.object(bootstrap, "_run_cmd", side_effect=_fake_run):
      bootstrap._pip_install_args_with_fallback(
        "py.exe",
        ["numpy>=2.0"],
        ".",
        env={"NO_PROXY": "*"},
        log_cb=lambda _m: None,
      )

    self.assertEqual(len(calls), 2)
    self.assertIn("https://pypi.tuna.tsinghua.edu.cn/simple", calls[0])
    self.assertIn("https://mirrors.aliyun.com/pypi/simple/", calls[1])

  def test_apply_update_passes_proxy_env_to_fetch_and_reset(self) -> None:
    sentinel_env = {"HTTPS_PROXY": "http://127.0.0.1:7890", "HTTP_PROXY": "http://127.0.0.1:7890"}
    recorded: list[tuple[list[str], dict[str, str] | None]] = []

    def _fake_run_cmd(cmd, cwd, log_file=None, log_cb=None, env=None, hide_window=False):  # noqa: ANN001
      recorded.append((list(cmd), env))
      if "rev-parse" in cmd:
        return "abc1234"
      return ""

    with tempfile.TemporaryDirectory() as td:
      with (
        mock.patch.object(apply_update, "_find_git", return_value="git"),
        mock.patch.object(apply_update, "_run_cmd", side_effect=_fake_run_cmd),
        mock.patch("core.proxy_env.build_subprocess_proxy_env_for_project", return_value=sentinel_env),
        mock.patch("tools.bootstrap.check_environment_ready", return_value={"missing": []}),
        mock.patch("tools.bootstrap.refresh_autostart_if_enabled"),
        mock.patch("tools.bootstrap.save_bootstrap_stamp"),
        mock.patch("tools.migrations.runner.run_pending_migrations", return_value={"applied": []}),
      ):
        apply_update._run_update_pipeline(td, 0, "main", os.path.join(td, "u.log"), echo_stdout=False)

    fetch_call = next(c for c in recorded if "fetch" in c[0])
    reset_call = next(c for c in recorded if "reset" in c[0] and "--hard" in c[0])
    self.assertIs(fetch_call[1], sentinel_env)
    self.assertIs(reset_call[1], sentinel_env)


class TestBuildReleaseDualPackages(unittest.TestCase):
  def test_build_release_emits_verified_full_and_patch_without_git(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      base = Path(td)
      repo = base / "source"
      repo.mkdir()
      _git(repo, "init", "-b", "main")
      _git(repo, "config", "user.name", "Dev")
      _git(repo, "config", "user.email", "dev@example.invalid")
      _git(repo, "remote", "add", "origin", "https://github.com/example/private-dev-repo.git")

      _write_text(repo / ".gitattributes", "预览/ export-ignore\ntests/ export-ignore\ndocs/ export-ignore\n.agents/ export-ignore\n")
      _write_text(repo / ".gitignore", "data/\nui/dist/\nhost/PhanesDBHost.exe\nhost/phanesdb.ico\nplugins/*/config.json\nplugins/*/data/\n")
      _write_text(repo / "PhanesDB.exe", "launcher")
      _write_text(repo / "app_host.py", "VERSION = 1\n")
      _write_text(repo / "requirements.txt", "websockets>=14.0\n")
      _write_text(repo / "host/phanesdb.svg", "<svg/>")
      _write_text(repo / "host/build_icon.py", "print(1)\n")
      _write_text(repo / "host/PhanesDBHost.cs", "// host\n")
      _write_text(repo / "tools/bootstrap_helpers.py", (PROJECT_ROOT / "tools" / "bootstrap_helpers.py").read_text(encoding="utf-8"))
      _write_text(repo / "预览/home.png", "fake-png-bytes" * 20)
      _write_text(repo / "tests/test_x.py", "pass\n")
      _write_text(repo / "docs/a.md", "# doc\n")
      _write_text(repo / ".agents/AGENTS.md", "# rules\n")
      _write_text(repo / ".github/workflows/release.yml", "name: x\n")
      _git(repo, "add", ".")
      _git(repo, "commit", "-m", "Release v1.2.2")

      # 模拟已构建产物与不应打包的敏感数据
      _write_text(repo / "ui/dist/index.html", "<html>v1.2.2</html>")
      _write_text(repo / "ui/dist/assets/app.js", "console.log(1)")
      _write_text(repo / "host/PhanesDBHost.exe", "host-bin")
      _write_text(repo / "host/phanesdb.ico", "ico-bin")
      _write_text(repo / "data/app_settings.json", '{"secret":"nope"}')
      _write_text(repo / "plugins/twitter/config.json", '{"cookie":"secret"}')
      _write_text(repo / "plugins/twitter/data/twitter.db", "sqlite")

      out_dir = base / "dist-release"
      res = build_release.build_release(
        root=repo,
        output_dir=out_dir,
        version="v1.2.2",
        repo="example/public-app",
        log_cb=lambda _m: None,
      )
      full_zip = Path(res["full_zip"])
      patch_zip = Path(res["patch_zip"])
      checksums_path = Path(res["checksums"])
      meta_path = Path(res["meta"])
      self.assertTrue(full_zip.is_file())
      self.assertTrue(patch_zip.is_file())
      self.assertTrue(checksums_path.is_file())
      self.assertTrue(meta_path.is_file())
      self.assertLess(patch_zip.stat().st_size, full_zip.stat().st_size)

      sums = parse_sha256sums(checksums_path.read_text(encoding="utf-8"))
      self.assertIn(full_zip.name, sums)
      self.assertIn(patch_zip.name, sums)

      with zipfile.ZipFile(patch_zip, "r") as zf:
        patch_names = zf.namelist()
        self.assertFalse(any("/.git/" in n for n in patch_names))
        self.assertFalse(any("/.venv/" in n for n in patch_names))
        self.assertFalse(any("/预览/" in n or "/tests/" in n or "/docs/" in n or "/.agents/" in n or "/.github/" in n for n in patch_names))
        rel_json = json.loads(zf.read("PhanesDB/release.json").decode("utf-8"))
        self.assertEqual(rel_json["channel"], "release")
        self.assertEqual(rel_json["version"], "1.2.2")
        self.assertEqual(rel_json["tag"], "v1.2.2")
        self.assertEqual(rel_json["repo"], "example/public-app")
        self.assertNotIn("private-dev-repo", json.dumps(rel_json))
        manifest = json.loads(zf.read("PhanesDB/release_manifest.json").decode("utf-8"))
        self.assertIn("ui/dist/index.html", manifest["files"])
        self.assertIn("PhanesDB.exe", manifest["files"])
        self.assertNotIn("release.json", manifest["files"])

      with zipfile.ZipFile(full_zip, "r") as zf:
        full_names = zf.namelist()
        self.assertFalse(any("/.git/" in n for n in full_names))
        self.assertTrue(any("/.venv/Scripts/python.exe" in n for n in full_names))


if __name__ == "__main__":
  unittest.main()
