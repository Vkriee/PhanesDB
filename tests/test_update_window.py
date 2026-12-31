"""离线单元测试：覆盖独立更新进度窗口状态机、主题派生、实时命令流、无窗口启动与故障回退。"""

from __future__ import annotations

import json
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

from core import updater  # noqa: E402
from tools import apply_update, host_compiler, update_window  # noqa: E402


class TestUpdaterThemeAndState(unittest.TestCase):
  def test_theme_follows_user_dark_and_light_configs(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      presets_dir = os.path.join(tmp, "ui", "src", "theme", "presets")
      cfg_dir = os.path.join(tmp, "data", "config")
      os.makedirs(presets_dir, exist_ok=True)
      os.makedirs(cfg_dir, exist_ok=True)
      with open(os.path.join(presets_dir, "dark.json"), "w", encoding="utf-8") as f:
        json.dump({"seed": {"accent": "#f07197", "neutral": "#0e0e11", "mode": "dark"}}, f)
      with open(os.path.join(presets_dir, "light.json"), "w", encoding="utf-8") as f:
        json.dump({"seed": {"accent": "#db2777", "neutral": "#ffffff", "mode": "light"}}, f)

      # 默认无配置文件 -> 深色回退
      th_default = update_window.load_updater_theme(tmp)
      self.assertTrue(th_default.is_dark)
      self.assertEqual(th_default.accent, "#f07197")

      # 写入浅色主题 + 自定义强调色覆盖
      with open(os.path.join(cfg_dir, "theme.json"), "w", encoding="utf-8") as f:
        json.dump({
          "version": 1,
          "preset": "light",
          "seed": {"accent": "#facc15", "neutral": "#f8fafc", "mode": "light"},
          "overrides": {"--status-danger": "#cc0000"},
        }, f)
      th_light = update_window.load_updater_theme(tmp)
      self.assertFalse(th_light.is_dark)
      self.assertEqual(th_light.accent, "#facc15")
      self.assertEqual(th_light.danger, "#cc0000")
      # 亮黄按钮底色需自动选深色按钮文字保证可读性
      self.assertNotEqual(th_light.btn_text.lower(), "#ffffff")

  def test_theme_corrupt_json_falls_back_cleanly(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      cfg_dir = os.path.join(tmp, "data", "config")
      os.makedirs(cfg_dir, exist_ok=True)
      with open(os.path.join(cfg_dir, "theme.json"), "w", encoding="utf-8") as f:
        f.write("{broken json")
      th = update_window.load_updater_theme(tmp)
      self.assertTrue(th.is_dark)
      self.assertTrue(th.bg.startswith("#") and len(th.bg) == 7)

  def test_state_lifecycle_progress_and_retry_reset(self) -> None:
    st = update_window.UpdateState()
    st.started_at = 10.0
    self.assertEqual(st.counter_text(), "第 1 / 6 步")
    st.apply_stage("wait_exit", "skipped", "无需等待", now=10.5)
    st.apply_stage("pull_code", "running", now=11.0)
    self.assertEqual(st.counter_text(), "第 2 / 6 步")
    self.assertGreater(st.progress_fraction(), 0.15)
    st.apply_stage("pull_code", "done", now=13.2)
    self.assertEqual(st.get_stage("pull_code").display_status(), "已完成 · 2.2s")

    st.mark_failed("网络连接超时", "sync_deps", now=15.0)
    self.assertEqual(st.phase, "failed")
    self.assertEqual(st.counter_text(), "第 3 / 6 步中断")
    self.assertIn("更新运行依赖", st.headline)

    st.reset()
    self.assertEqual(st.phase, "running")
    self.assertEqual(st.failed_stage_key, "")
    self.assertEqual(st.progress_fraction(), 0.0)

    st.mark_done("abc1234", now=20.0)
    self.assertEqual(st.phase, "done")
    self.assertEqual(st.progress_fraction(), 1.0)
    self.assertEqual(st.counter_text(), "全部完成")
    self.assertEqual(st.headline, "已更新至 abc1234")

  def test_state_supports_custom_bootstrap_stages_and_copy(self) -> None:
    st = update_window.UpdateState(
      stage_defs=update_window.BOOTSTRAP_STAGE_DEFS,
      copy=update_window.BOOTSTRAP_WINDOW_COPY,
    )
    self.assertEqual(len(st.stages), 5)
    self.assertEqual(st.counter_text(), "第 1 / 5 步")
    self.assertEqual(st.headline, "正在检查运行环境…")
    st.apply_stage("prepare_venv", "skipped", "已就绪", now=1.0)
    st.mark_failed("缺少 Node.js", "build_ui", now=2.0)
    self.assertEqual(st.counter_text(), "第 3 / 5 步中断")
    self.assertEqual(st.headline, "环境构建未完成：构建前端界面失败")
    st.reset()
    self.assertEqual(st.phase, "running")
    self.assertEqual(len(st.stages), 5)
    self.assertEqual(st.headline, "正在检查运行环境…")
    st.mark_done(now=3.0)
    self.assertEqual(st.headline, "环境构建已完成")
    self.assertEqual(st.counter_text(), "全部完成")
    self.assertEqual(
      update_window.summarize_error_text("", empty_fallback=update_window.BOOTSTRAP_WINDOW_COPY.empty_error_text),
      "环境构建过程中遇到未知错误，请查看详细日志。",
    )


class TestStreamingAndFallback(unittest.TestCase):
  def test_apply_update_run_cmd_streams_lines_and_reports_nonzero_exit(self) -> None:
    lines: list[str] = []
    out = apply_update._run_cmd(
      [sys.executable, "-c", "print('line-one'); print('line-two')"],
      cwd=PROJECT_ROOT,
      log_cb=lines.append,
      hide_window=True,
    )
    self.assertIn("line-one", out)
    self.assertIn("line-two", out)
    self.assertTrue(any("line-one" in ln for ln in lines))
    self.assertTrue(any("line-two" in ln for ln in lines))

    err_lines: list[str] = []
    with self.assertRaises(RuntimeError) as ctx:
      apply_update._run_cmd(
        [sys.executable, "-c", "import sys; print('boom-reason', file=sys.stderr); sys.exit(7)"],
        cwd=PROJECT_ROOT,
        log_cb=err_lines.append,
        hide_window=True,
      )
    self.assertIn("exit=7", str(ctx.exception))
    self.assertIn("boom-reason", str(ctx.exception))

  def test_host_compiler_capture_context_streams_output(self) -> None:
    logs: list[str] = []
    with host_compiler.capture_subprocess_output(True, hide_window=True):
      host_compiler._run_cmd(
        [sys.executable, "-c", "print('stream-check-ok')"],
        cwd=PROJECT_ROOT,
        log_cb=logs.append,
        stream_output=True,
      )
    self.assertTrue(any("stream-check-ok" in ln for ln in logs))

  def test_gui_unavailable_falls_back_to_cli(self) -> None:
    fake_mod = types.SimpleNamespace(
      run_updater_gui=mock.Mock(side_effect=RuntimeError("no display"))
    )
    with tempfile.TemporaryDirectory() as tmp:
      with mock.patch.dict(sys.modules, {"tools.update_window": fake_mod}), mock.patch.object(
        apply_update, "_run_cli_mode", return_value=0
      ) as mock_cli:
        rc = apply_update.main(["--root", tmp, "--no-relaunch"])
    self.assertEqual(rc, 0)
    mock_cli.assert_called_once()

  def test_launch_helper_prefers_windowless_pythonw_when_gui_present(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      tools_dir = os.path.join(tmp, "tools")
      os.makedirs(tools_dir, exist_ok=True)
      for name in ("apply_update.py", "update_window.py"):
        with open(os.path.join(tools_dir, name), "w", encoding="utf-8") as f:
          f.write("# stub\n")
      fake_py = os.path.join(tmp, "python.exe")
      fake_pyw = os.path.join(tmp, "pythonw.exe")
      for p in (fake_py, fake_pyw):
        with open(p, "wb") as f:
          f.write(b"")

      with mock.patch.object(
        updater, "get_local_repo_info",
        return_value={"is_git_repo": True, "git_available": True, "branch": "main"},
      ), mock.patch.object(updater.sys, "executable", fake_py), mock.patch.object(
        updater.subprocess, "Popen"
      ) as mock_popen:
        res = updater.launch_apply_update_helper(tmp, wait_pid=1234)

      self.assertTrue(res["ok"])
      called_cmd = mock_popen.call_args.args[0]
      self.assertEqual(called_cmd[0], fake_pyw)
      self.assertNotIn("--cli", called_cmd)
      flags = mock_popen.call_args.kwargs.get("creationflags", 0)
      if os.name == "nt":
        self.assertEqual(flags & getattr(subprocess, "CREATE_NEW_CONSOLE", 0), 0)

  def test_launch_helper_falls_back_to_cli_without_gui_script(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      tools_dir = os.path.join(tmp, "tools")
      os.makedirs(tools_dir, exist_ok=True)
      with open(os.path.join(tools_dir, "apply_update.py"), "w", encoding="utf-8") as f:
        f.write("# stub\n")
      fake_py = os.path.join(tmp, "python.exe")
      fake_pyw = os.path.join(tmp, "pythonw.exe")
      for p in (fake_py, fake_pyw):
        with open(p, "wb") as f:
          f.write(b"")

      with mock.patch.object(
        updater, "get_local_repo_info",
        return_value={"is_git_repo": True, "git_available": True, "branch": "dev"},
      ), mock.patch.object(updater.sys, "executable", fake_pyw), mock.patch.object(
        updater.subprocess, "Popen"
      ) as mock_popen:
        res = updater.launch_apply_update_helper(tmp, wait_pid=42)

      self.assertTrue(res["ok"])
      called_cmd = mock_popen.call_args.args[0]
      self.assertEqual(called_cmd[0], fake_py)
      self.assertIn("--cli", called_cmd)
      self.assertEqual(called_cmd[called_cmd.index("--branch") + 1], "dev")


if __name__ == "__main__":
  unittest.main()
