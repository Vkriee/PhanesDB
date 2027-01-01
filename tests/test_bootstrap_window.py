"""离线单元测试：覆盖启动环境构建进度窗口流水线、日志隔离、取消/重试与 CLI 兜底。"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
  sys.path.insert(0, PROJECT_ROOT)

from tools import bootstrap  # noqa: E402


class _FakeReporter:
  def __init__(self, *, cancel_on: str = "") -> None:
    self.stages: list[tuple[str, str, str]] = []
    self.statuses: list[str] = []
    self.logs: list[str] = []
    self.done_calls: list[str] = []
    self.failed_calls: list[tuple[str, str]] = []
    self._cancel_on = cancel_on
    self._cancelled = False

  def is_cancelled(self) -> bool:
    return self._cancelled

  def stage(self, key: str, status: str, detail: str = "") -> None:
    self.stages.append((key, status, detail))
    if self._cancel_on and key == self._cancel_on and status == "done":
      self._cancelled = True

  def status(self, text: str) -> None:
    self.statuses.append(text)

  def log(self, line: str) -> None:
    self.logs.append(line)

  def done(self, version: str = "") -> None:
    self.done_calls.append(version)

  def failed(self, error_message: str, stage_key: str = "") -> None:
    self.failed_calls.append((error_message, stage_key))


class TestBootstrapPipeline(unittest.TestCase):
  def test_pipeline_reports_all_five_stages_and_skips_ready_steps(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      venv_py = bootstrap.get_venv_python(tmp, windowless=False)
      os.makedirs(os.path.dirname(venv_py), exist_ok=True)
      with open(venv_py, "wb") as f:
        f.write(b"")
      req_path = os.path.join(tmp, "requirements.txt")
      with open(req_path, "w", encoding="utf-8") as f:
        f.write("websockets>=12\n")
      ui_dist = os.path.join(tmp, "ui", "dist")
      os.makedirs(ui_dist, exist_ok=True)
      with open(os.path.join(ui_dist, "index.html"), "w", encoding="utf-8") as f:
        f.write("<html></html>")
      host_dir = os.path.join(tmp, "host")
      os.makedirs(host_dir, exist_ok=True)
      with open(os.path.join(host_dir, "PhanesDBHost.exe"), "wb") as f:
        f.write(b"exe")
      update_log = os.path.join(tmp, "data", "last_update.log")
      os.makedirs(os.path.dirname(update_log), exist_ok=True)
      with open(update_log, "w", encoding="utf-8") as f:
        f.write("keep-update-log")
      bootstrap.save_bootstrap_stamp(tmp)
      boot_log = os.path.join(tmp, bootstrap.BOOTSTRAP_LOG_REL)
      reporter = _FakeReporter()

      with mock.patch.object(bootstrap, "_venv_has_required_modules", return_value=True), mock.patch.object(
        bootstrap, "refresh_autostart_if_enabled"
      ), mock.patch("tools.migrations.runner.ensure_fresh_install_state"):
        result = bootstrap._run_bootstrap_pipeline(
          tmp,
          log_file=boot_log,
          reporter=reporter,
          hide_windows=True,
          echo_stdout=False,
        )

      self.assertEqual(result, venv_py)
      self.assertEqual(reporter.done_calls, [""])
      self.assertEqual(reporter.failed_calls, [])
      self.assertEqual(
        reporter.stages,
        [
          ("prepare_venv", "running", ""),
          ("prepare_venv", "skipped", "已就绪"),
          ("sync_deps", "running", ""),
          ("sync_deps", "skipped", "无需更新"),
          ("build_ui", "running", ""),
          ("build_ui", "skipped", "无需更新"),
          ("build_host", "running", ""),
          ("build_host", "skipped", "无需更新"),
          ("init_config", "running", ""),
          ("init_config", "done", ""),
        ],
      )
      self.assertTrue(os.path.isfile(boot_log))
      with open(boot_log, "r", encoding="utf-8") as f:
        self.assertIn("环境已全部就绪", f.read())
      with open(update_log, "r", encoding="utf-8") as f:
        self.assertEqual(f.read(), "keep-update-log")

  def test_pipeline_absent_ui_dir_skips_frontend(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      self.assertEqual(bootstrap._needs_frontend_build(tmp), (False, "无前端目录"))

  def test_pipeline_failure_reports_failed_stage_and_retry_resets_log(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      os.makedirs(os.path.join(tmp, "ui"), exist_ok=True)
      boot_log = os.path.join(tmp, bootstrap.BOOTSTRAP_LOG_REL)
      os.makedirs(os.path.dirname(boot_log), exist_ok=True)
      with open(boot_log, "w", encoding="utf-8") as f:
        f.write("stale-log-line\n")

      reporter = _FakeReporter()
      venv_py = bootstrap.get_venv_python(tmp, windowless=False)
      with mock.patch.object(bootstrap, "ensure_venv", return_value=venv_py), mock.patch.object(
        bootstrap, "sync_python_requirements", return_value=venv_py
      ), mock.patch.object(
        bootstrap, "ensure_frontend_built", side_effect=RuntimeError("未检测到 Node.js / npm，无法构建前端界面")
      ):
        with self.assertRaises(RuntimeError):
          bootstrap._run_bootstrap_pipeline(
            tmp,
            log_file=boot_log,
            reporter=reporter,
            hide_windows=True,
            echo_stdout=False,
          )

      self.assertEqual(len(reporter.failed_calls), 1)
      msg, stage_key = reporter.failed_calls[0]
      self.assertEqual(stage_key, "build_ui")
      self.assertIn("Node.js", msg)
      with open(boot_log, "r", encoding="utf-8") as f:
        content = f.read()
      self.assertNotIn("stale-log-line", content)
      self.assertIn("初始化失败", content)

  def test_pipeline_cancel_raises_interrupted_without_failed_event(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      reporter = _FakeReporter(cancel_on="prepare_venv")
      with mock.patch.object(bootstrap, "ensure_venv", return_value="py"):
        with self.assertRaises(InterruptedError):
          bootstrap._run_bootstrap_pipeline(tmp, reporter=reporter, echo_stdout=False)
      self.assertEqual(reporter.failed_calls, [])

  def test_friendly_error_hint_maps_common_causes(self) -> None:
    self.assertIn("Node.js", bootstrap._friendly_error_hint("未检测到 Node.js / npm"))
    self.assertIn("C# 编译器", bootstrap._friendly_error_hint("未找到 C# 编译器 (csc.exe)"))
    self.assertIn("网络", bootstrap._friendly_error_hint("Read timed out connecting to pypi"))
    self.assertIn("依赖安装", bootstrap._friendly_error_hint("pip install exited with 1"))

  def test_friendly_error_hint_avoids_false_positives(self) -> None:
    npm_timeout = bootstrap._friendly_error_hint("npm ci failed: request timed out")
    self.assertIn("网络", npm_timeout)
    self.assertNotIn("未检测到 Node.js", npm_timeout)
    npm_build = bootstrap._friendly_error_hint("npm run build failed: syntax error in App.vue")
    self.assertIn("前端", npm_build)
    self.assertNotIn("未检测到 Node.js", npm_build)
    venv_path = bootstrap._friendly_error_hint(r"PermissionError: E:\app\.venv\Scripts\something.exe")
    self.assertNotIn("虚拟环境创建失败", venv_path)
    venv_fail = bootstrap._friendly_error_hint("虚拟环境创建失败，未生成 .venv\\Scripts\\python.exe")
    self.assertIn("虚拟环境创建失败", venv_fail)


class TestBootstrapMainFallback(unittest.TestCase):
  def test_main_gui_unavailable_falls_back_inline_when_stdout_present(self) -> None:
    fake_mod = types.SimpleNamespace(
      BOOTSTRAP_STAGE_DEFS=(),
      BOOTSTRAP_WINDOW_COPY=None,
      run_updater_gui=mock.Mock(side_effect=RuntimeError("no tkinter")),
    )
    with tempfile.TemporaryDirectory() as tmp:
      with mock.patch.dict(sys.modules, {"tools.update_window": fake_mod}), mock.patch.object(
        bootstrap, "_run_cli_mode", return_value=0
      ) as mock_cli:
        rc = bootstrap.main(["--root", tmp, "--pause-on-error"])
    self.assertEqual(rc, 0)
    mock_cli.assert_called_once()

  def test_main_gui_unavailable_spawns_cli_console_when_windowless(self) -> None:
    fake_mod = types.SimpleNamespace(
      BOOTSTRAP_STAGE_DEFS=(),
      BOOTSTRAP_WINDOW_COPY=None,
      run_updater_gui=mock.Mock(side_effect=RuntimeError("no tkinter")),
    )
    with tempfile.TemporaryDirectory() as tmp:
      with mock.patch.dict(sys.modules, {"tools.update_window": fake_mod}), mock.patch.object(
        bootstrap.sys, "stdout", None
      ), mock.patch.object(bootstrap, "_spawn_cli_console", return_value=0) as mock_spawn:
        rc = bootstrap.main(["--root", tmp, "--launch-after", "--autostart"])
    self.assertEqual(rc, 0)
    mock_spawn.assert_called_once_with(tmp, ["--root", tmp, "--launch-after", "--autostart"])

  def test_main_gui_forwards_extra_args_to_relaunch_fn(self) -> None:
    captured: dict[str, object] = {}

    def _fake_gui(root, log_file, worker_fn, relaunch_fn=None, **kwargs):
      captured["root"] = root
      captured["log_file"] = log_file
      captured["relaunch_fn"] = relaunch_fn
      captured["kwargs"] = kwargs
      return 0

    fake_mod = types.SimpleNamespace(
      BOOTSTRAP_STAGE_DEFS=(("prepare_venv", "准备虚拟环境"),),
      BOOTSTRAP_WINDOW_COPY=object(),
      run_updater_gui=_fake_gui,
    )
    with tempfile.TemporaryDirectory() as tmp:
      with mock.patch.dict(sys.modules, {"tools.update_window": fake_mod}), mock.patch.object(
        bootstrap, "launch_app_detached"
      ) as mock_launch:
        rc = bootstrap.main(["--root", tmp, "--launch-after", "--autostart"])
        self.assertEqual(rc, 0)
        self.assertEqual(captured["log_file"], os.path.join(tmp, bootstrap.BOOTSTRAP_LOG_REL))
        relaunch_fn = captured["relaunch_fn"]
        self.assertTrue(callable(relaunch_fn))
        relaunch_fn()
        mock_launch.assert_called_once_with(tmp, extra_args=["--autostart"])

  def test_gui_fallback_preserves_reason_in_bootstrap_log(self) -> None:
    fake_mod = types.SimpleNamespace(
      BOOTSTRAP_STAGE_DEFS=(),
      BOOTSTRAP_WINDOW_COPY=None,
      run_updater_gui=mock.Mock(side_effect=RuntimeError("tk missing")),
    )
    with tempfile.TemporaryDirectory() as tmp:
      venv_py = bootstrap.get_venv_python(tmp, windowless=False)
      os.makedirs(os.path.dirname(venv_py), exist_ok=True)
      with open(venv_py, "wb") as f:
        f.write(b"")
      host_dir = os.path.join(tmp, "host")
      os.makedirs(host_dir, exist_ok=True)
      with open(os.path.join(host_dir, "PhanesDBHost.exe"), "wb") as f:
        f.write(b"exe")
      with mock.patch.dict(sys.modules, {"tools.update_window": fake_mod}), mock.patch.object(
        bootstrap, "refresh_autostart_if_enabled"
      ), mock.patch("tools.migrations.runner.ensure_fresh_install_state"):
        rc = bootstrap.main(["--root", tmp])
      self.assertEqual(rc, 0)
      with open(os.path.join(tmp, bootstrap.BOOTSTRAP_LOG_REL), "r", encoding="utf-8") as f:
        content = f.read()
      self.assertIn("tk missing", content)
      self.assertIn("环境已全部就绪", content)

  def test_spawn_cli_console_errors_when_only_pythonw_available(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      fake_pyw = os.path.join(tmp, "pythonw.exe")
      fake_store_py = os.path.join(tmp, "Microsoft", "WindowsApps", "python.exe")
      os.makedirs(os.path.dirname(fake_store_py), exist_ok=True)
      with open(fake_pyw, "wb") as f:
        f.write(b"")
      with open(fake_store_py, "wb") as f:
        f.write(b"")
      with mock.patch.object(bootstrap.sys, "executable", fake_pyw), mock.patch.object(
        bootstrap.shutil, "which", return_value=fake_store_py
      ), mock.patch.object(bootstrap, "_show_error_box") as mock_msg, mock.patch.object(
        bootstrap.subprocess, "Popen"
      ) as mock_popen:
        rc = bootstrap._spawn_cli_console(tmp, ["--root", tmp])
      self.assertEqual(rc, 1)
      mock_popen.assert_not_called()
      mock_msg.assert_called_once()

  def test_spawn_cli_console_uses_sibling_python_and_keep_log(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      fake_pyw = os.path.join(tmp, "pythonw.exe")
      fake_py = os.path.join(tmp, "python.exe")
      for p in (fake_pyw, fake_py):
        with open(p, "wb") as f:
          f.write(b"")
      with mock.patch.object(bootstrap.sys, "executable", fake_pyw), mock.patch.object(
        bootstrap.subprocess, "Popen"
      ) as mock_popen:
        rc = bootstrap._spawn_cli_console(tmp, ["--root", tmp, "--autostart"])
      self.assertEqual(rc, 0)
      cmd = mock_popen.call_args.args[0]
      self.assertEqual(cmd[0], fake_py)
      self.assertIn("--cli", cmd)
      self.assertIn("--keep-log", cmd)


def _load_legacy_launcher():
  path = os.path.join(PROJECT_ROOT, "启动器.pyw")
  spec = importlib.util.spec_from_file_location("phanesdb_legacy_launcher_test", path)
  mod = importlib.util.module_from_spec(spec)
  assert spec and spec.loader
  spec.loader.exec_module(mod)
  return mod


class TestLegacyLauncher(unittest.TestCase):
  def test_launcher_prefers_pythonw_without_cli_when_gui_present(self) -> None:
    mod = _load_legacy_launcher()
    with tempfile.TemporaryDirectory() as tmp:
      tools_dir = os.path.join(tmp, "tools")
      os.makedirs(tools_dir, exist_ok=True)
      for name in ("bootstrap.py", "update_window.py"):
        with open(os.path.join(tools_dir, name), "w", encoding="utf-8") as f:
          f.write("# stub\n")
      fake_py = os.path.join(tmp, "python.exe")
      fake_pyw = os.path.join(tmp, "pythonw.exe")
      for p in (fake_py, fake_pyw):
        with open(p, "wb") as f:
          f.write(b"")

      with mock.patch.object(mod, "ROOT", tmp), mock.patch.object(mod.sys, "executable", fake_py), mock.patch.object(
        mod.sys, "argv", ["启动器.pyw", "--autostart"]
      ), mock.patch.object(mod.subprocess, "Popen") as mock_popen:
        mod._launch_bootstrap_ui()

      called_cmd = mock_popen.call_args.args[0]
      self.assertEqual(called_cmd[0], fake_pyw)
      self.assertNotIn("--cli", called_cmd)
      self.assertNotIn("--pause-on-error", called_cmd)
      self.assertIn("--autostart", called_cmd)
      flags = mock_popen.call_args.kwargs.get("creationflags", 0)
      if os.name == "nt":
        self.assertEqual(flags & getattr(subprocess, "CREATE_NEW_CONSOLE", 0), 0)

  def test_launcher_falls_back_to_cli_console_when_gui_missing(self) -> None:
    mod = _load_legacy_launcher()
    with tempfile.TemporaryDirectory() as tmp:
      tools_dir = os.path.join(tmp, "tools")
      os.makedirs(tools_dir, exist_ok=True)
      with open(os.path.join(tools_dir, "bootstrap.py"), "w", encoding="utf-8") as f:
        f.write("# stub\n")
      fake_py = os.path.join(tmp, "python.exe")
      fake_pyw = os.path.join(tmp, "pythonw.exe")
      for p in (fake_py, fake_pyw):
        with open(p, "wb") as f:
          f.write(b"")

      with mock.patch.object(mod, "ROOT", tmp), mock.patch.object(mod.sys, "executable", fake_pyw), mock.patch.object(
        mod.sys, "argv", ["启动器.pyw"]
      ), mock.patch.object(mod.subprocess, "Popen") as mock_popen:
        mod._launch_bootstrap_ui()

      called_cmd = mock_popen.call_args.args[0]
      self.assertEqual(called_cmd[0], fake_py)
      self.assertIn("--cli", called_cmd)
      self.assertIn("--pause-on-error", called_cmd)
      flags = mock_popen.call_args.kwargs.get("creationflags", 0)
      if os.name == "nt":
        self.assertNotEqual(flags & getattr(subprocess, "CREATE_NEW_CONSOLE", 0), 0)


if __name__ == "__main__":
  unittest.main()
