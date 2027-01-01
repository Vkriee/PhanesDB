"""离线单元测试：覆盖发布打包器、代理镜像源切换与更新对齐代理透传。"""

from __future__ import annotations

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

from tools import apply_update, bootstrap, bootstrap_helpers, build_release  # noqa: E402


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

  def test_check_forbidden_arcnames_catches_sensitive_and_ignored_entries(self) -> None:
    names = [
      "PhanesDB/app_host.py",
      "PhanesDB/data/app_settings.json",
      "PhanesDB/plugins/twitter/config.json",
      "PhanesDB/plugins/pixiv/data/pixiv.db",
      "PhanesDB/host/abc_PhanesDBHost.exe",
      "PhanesDB/.venv/pyvenv.cfg",
      "PhanesDB/.git/worktrees/fork/HEAD",
      "PhanesDB/core/foo.pyc",
      "PhanesDB/预览/home.png",
      "PhanesDB/notes.dev.md",
      "OtherRoot/evil.txt",
    ]
    bad = build_release._check_forbidden_arcnames(names, "PhanesDB", ["预览/", "notes.dev.md"])
    self.assertEqual(len(bad), 10)
    self.assertTrue(any("data/app_settings.json" in x for x in bad))
    self.assertTrue(any("plugins/twitter/config.json" in x for x in bad))
    self.assertTrue(any("预览/home.png" in x for x in bad))
    self.assertTrue(any("notes.dev.md" in x for x in bad))
    self.assertTrue(any("OtherRoot/evil.txt" in x for x in bad))

  def test_check_source_repo_rejects_dirty_unpushed_and_missing_prebuilt(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      base = Path(td)
      bare = base / "remote.git"
      bare.mkdir()
      _git(bare, "init", "--bare", "-b", "main")
      repo = base / "repo"
      _git(base, "clone", bare.as_uri(), str(repo))
      _git(repo, "config", "user.name", "Tester")
      _git(repo, "config", "user.email", "tester@example.invalid")
      for rel in build_release._REQUIRED_PREBUILT_RELS:
        if rel not in ("ui/dist/index.html", "host/PhanesDBHost.exe", "host/phanesdb.ico"):
          _write_text(repo / rel, "ok\n")
      _git(repo, "add", ".")
      _git(repo, "commit", "-m", "init")
      _git(repo, "push", "-u", "origin", "main")

      # Fault 1: 缺少预构建产物
      with self.assertRaisesRegex(RuntimeError, "缺少必备运行文件"):
        build_release.check_source_repo(repo, "git", allow_local_remote=True)

      _write_text(repo / "ui/dist/index.html", "<html></html>")
      _write_text(repo / "host/PhanesDBHost.exe", "exe")
      _write_text(repo / "host/phanesdb.ico", "ico")

      # Fault 2: 本地远端地址被默认拦截
      with self.assertRaisesRegex(RuntimeError, "本地路径"):
        build_release.check_source_repo(repo, "git", allow_local_remote=False)

      # Fault 3: 工作区脏改动被拦截
      _write_text(repo / "app_host.py", "changed\n")
      with self.assertRaisesRegex(RuntimeError, "未提交改动"):
        build_release.check_source_repo(repo, "git", allow_local_remote=True)

      # Fault 4: 未推送提交被拦截
      _git(repo, "add", "app_host.py")
      _git(repo, "commit", "-m", "local only")
      with self.assertRaisesRegex(RuntimeError, "不一致"):
        build_release.check_source_repo(repo, "git", allow_local_remote=True)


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


class TestBuildReleaseEndToEnd(unittest.TestCase):
  def test_build_release_and_subsequent_git_update_roundtrip(self) -> None:
    with tempfile.TemporaryDirectory() as td:
      base = Path(td)
      bare = base / "remote.git"
      bare.mkdir()
      _git(bare, "init", "--bare", "-b", "main")
      _git(bare, "config", "uploadpack.allowFilter", "true")
      _git(bare, "config", "uploadpack.allowAnySHA1InWant", "true")

      repo = base / "source"
      _git(base, "clone", bare.as_uri(), str(repo))
      _git(repo, "config", "user.name", "Dev")
      _git(repo, "config", "user.email", "dev@example.invalid")

      _write_text(repo / ".gitattributes", "预览/ export-ignore\ntests/ export-ignore\ndocs/ export-ignore\n.agents/ export-ignore\n")
      _write_text(repo / ".gitignore", "data/\nui/dist/\nhost/PhanesDBHost.exe\nhost/phanesdb.ico\nplugins/*/config.json\nplugins/*/data/\n")
      _write_text(repo / "PhanesDB.exe", "launcher")
      _write_text(repo / "app_host.py", "VERSION = 1\n")
      _write_text(repo / "requirements.txt", "websockets>=14.0\n")
      _write_text(repo / "host/phanesdb.svg", "<svg/>")
      _write_text(repo / "host/build_icon.py", "print(1)\n")
      _write_text(repo / "host/PhanesDBHost.cs", "// host\n")
      _write_text(repo / "tools/bootstrap_helpers.py", (PROJECT_ROOT / "tools" / "bootstrap_helpers.py").read_text(encoding="utf-8"))
      _write_text(repo / "预览/home.png", "fake-png-bytes" * 200)
      _write_text(repo / "tests/test_x.py", "pass\n")
      _write_text(repo / "docs/a.md", "# doc\n")
      _write_text(repo / ".agents/AGENTS.md", "# rules\n")
      _git(repo, "add", ".")
      _git(repo, "commit", "-m", "v1")
      _git(repo, "push", "-u", "origin", "main")
      v1_sha = _git(repo, "rev-parse", "HEAD")

      # 模拟已成功启动过的运行环境中的忽略文件与敏感配置
      _write_text(repo / "ui/dist/index.html", "<html>v1</html>")
      _write_text(repo / "host/PhanesDBHost.exe", "host-bin")
      _write_text(repo / "host/phanesdb.ico", "ico-bin")
      _write_text(repo / "data/app_settings.json", '{"secret":"nope"}')
      _write_text(repo / "plugins/twitter/config.json", '{"cookie":"secret"}')
      _write_text(repo / "plugins/twitter/data/twitter.db", "sqlite")

      out_zip = base / "PhanesDB-release-test.zip"
      res = build_release.build_release(
        root=repo,
        output_zip=out_zip,
        allow_local_remote=True,
        log_cb=lambda _m: None,
      )
      self.assertTrue(out_zip.is_file())
      self.assertEqual(res["head"], v1_sha)

      # 解压到模拟用户目录并演练远端发布 v2 后的 Git 更新
      user_dir = base / "user_extract"
      with zipfile.ZipFile(out_zip, "r") as zf:
        zf.extractall(user_dir)
      unpacked = user_dir / "PhanesDB"
      self.assertFalse((unpacked / "预览").exists())
      self.assertFalse((unpacked / "tests").exists())
      self.assertFalse((unpacked / "docs").exists())
      self.assertFalse((unpacked / ".agents").exists())
      self.assertFalse((unpacked / "data").exists())
      self.assertFalse((unpacked / "plugins/twitter/config.json").exists())

      _write_text(repo / "app_host.py", "VERSION = 2\n")
      _write_text(repo / "new_runtime.py", "OK = True\n")
      _write_text(repo / "预览/new.png", "ignored-preview")
      _git(repo, "add", ".")
      _git(repo, "commit", "-m", "v2")
      _git(repo, "push", "origin", "main")
      v2_sha = _git(repo, "rev-parse", "HEAD")

      # 确认打包前的 v1 预览图 blob 确实未进入发布包对象库
      v1_preview_oid = _git(repo, "rev-parse", f"{v1_sha}:预览/home.png")
      packed_oids = set(
        _git(unpacked, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").splitlines()
      )
      self.assertNotIn(v1_preview_oid, packed_oids)

      _git(unpacked, "fetch", "--no-tags", "origin", "main")
      _git(unpacked, "reset", "--hard", "origin/main")
      self.assertEqual(_git(unpacked, "rev-parse", "HEAD"), v2_sha)
      diff_names = _git(unpacked, "diff", "--name-only", v1_sha, v2_sha).splitlines()
      self.assertIn("app_host.py", diff_names)
      self.assertIn("new_runtime.py", diff_names)
      self.assertEqual((unpacked / "app_host.py").read_text(encoding="utf-8"), "VERSION = 2\n")
      self.assertTrue((unpacked / "new_runtime.py").is_file())
      self.assertFalse((unpacked / "预览").exists())
      self.assertEqual(_git(unpacked, "status", "--porcelain", "--untracked-files=no"), "")


if __name__ == "__main__":
  unittest.main()
