"""PhanesDB 独立更新窗口状态模型与事件上报器 (tools/update_window_model.py).

纯 Python 标准库实现（零 GUI 依赖）：维护 6 步更新阶段状态、耗时格式化、
进度分数、失败归因与线程安全事件上报接口，供窗口层与离线单元测试复用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import queue
import threading
import time
from typing import Any

DEFAULT_STAGE_DEFS: tuple[tuple[str, str], ...] = (
  ("wait_exit", "等待主程序退出"),
  ("pull_code", "拉取最新代码"),
  ("sync_deps", "更新运行依赖"),
  ("build_ui", "重新打包界面"),
  ("build_host", "更新桌面外壳"),
  ("migrate", "检查数据迁移"),
)

RELEASE_STAGE_DEFS: tuple[tuple[str, str], ...] = (
  ("wait_exit", "等待主程序退出"),
  ("pull_code", "下载并应用更新包"),
  ("sync_deps", "更新运行依赖"),
  ("build_ui", "应用预构建界面"),
  ("build_host", "应用桌面外壳"),
  ("migrate", "检查数据迁移"),
)

@dataclass(frozen=True)
class ProgressWindowCopy:
  title: str = "PhanesDB 更新"
  preparing_headline: str = "正在准备更新…"
  done_headline: str = "更新已完成"
  done_with_version_fmt: str = "已更新至 {version}"
  failed_headline: str = "更新未完成"
  failed_stage_fmt: str = "更新未完成：{label}失败"
  empty_error_text: str = "更新过程中遇到未知错误，请查看详细日志。"
  close_confirm_text: str = "更新仍在进行中，现在关闭可能导致文件不完整。"
  continue_btn_text: str = "继续更新"
  auto_action_fmt: str = "共耗时 {elapsed}，{remain} 秒后自动重启"
  auto_action_btn_text: str = "立即重启"
  done_manual_fmt: str = "共耗时 {elapsed}，更新已完成"
  auto_action_failed_fmt: str = "更新已完成，但自动重启失败：{error}"

UPDATE_WINDOW_COPY = ProgressWindowCopy()

BOOTSTRAP_STAGE_DEFS: tuple[tuple[str, str], ...] = (
  ("prepare_venv", "准备虚拟环境"),
  ("sync_deps", "安装运行依赖"),
  ("build_ui", "构建前端界面"),
  ("build_host", "编译桌面外壳"),
  ("init_config", "初始化运行配置"),
)

BOOTSTRAP_WINDOW_COPY = ProgressWindowCopy(
  title="PhanesDB 环境构建",
  preparing_headline="正在检查运行环境…",
  done_headline="环境构建已完成",
  done_with_version_fmt="环境构建已完成",
  failed_headline="环境构建未完成",
  failed_stage_fmt="环境构建未完成：{label}失败",
  empty_error_text="环境构建过程中遇到未知错误，请查看详细日志。",
  close_confirm_text="环境构建仍在进行中，现在关闭可能导致环境不完整。",
  continue_btn_text="继续构建",
  auto_action_fmt="共耗时 {elapsed}，{remain} 秒后自动启动",
  auto_action_btn_text="立即启动",
  done_manual_fmt="共耗时 {elapsed}，环境构建已完成",
  auto_action_failed_fmt="环境构建已完成，但自动启动失败：{error}",
)

STATUS_LABELS: dict[str, str] = {
  "pending": "待执行",
  "running": "进行中…",
  "done": "已完成",
  "skipped": "无需更新",
  "error": "失败",
}

def format_elapsed(seconds: float) -> str:
  sec = max(0, int(seconds))
  mins, rem = divmod(sec, 60)
  return f"{mins:02d}:{rem:02d}"

def format_step_duration(seconds: float) -> str:
  if seconds < 0.1:
    return "0.1s"
  if seconds < 60.0:
    return f"{seconds:.1f}s"
  return format_elapsed(seconds)

def summarize_error_text(raw: str, max_len: int = 120, *, empty_fallback: str | None = None) -> str:
  text = " ".join(str(raw or "").strip().split())
  if not text:
    return empty_fallback or UPDATE_WINDOW_COPY.empty_error_text
  return text if len(text) <= max_len else text[: max_len - 1].rstrip() + "…"

@dataclass
class UpdateStage:
  key: str
  label: str
  status: str = "pending"
  detail: str = ""
  started_at: float | None = None
  elapsed_s: float | None = None

  def display_status(self) -> str:
    if self.detail:
      return self.detail
    base = STATUS_LABELS.get(self.status, self.status)
    if self.status in ("done", "error") and self.elapsed_s is not None and self.elapsed_s >= 0.05:
      return f"{base} · {format_step_duration(self.elapsed_s)}"
    return base

@dataclass
class UpdateState:
  stage_defs: tuple[tuple[str, str], ...] = DEFAULT_STAGE_DEFS
  copy: ProgressWindowCopy = UPDATE_WINDOW_COPY
  stages: list[UpdateStage] = field(default_factory=list)
  phase: str = "running"  # running | done | failed
  headline: str = ""
  version: str = ""
  error_message: str = ""
  failed_stage_key: str = ""
  started_at: float = field(default_factory=time.monotonic)
  finished_at: float | None = None
  log_count: int = 0
  last_log_line: str = ""

  def __post_init__(self) -> None:
    if not self.stages:
      self.stages = [UpdateStage(key=k, label=lbl) for k, lbl in self.stage_defs]
    if not self.headline:
      self.headline = self.copy.preparing_headline

  def reset(self) -> None:
    self.stages = [UpdateStage(key=k, label=lbl) for k, lbl in self.stage_defs]
    self.phase = "running"
    self.headline = self.copy.preparing_headline
    self.version = ""
    self.error_message = ""
    self.failed_stage_key = ""
    self.started_at = time.monotonic()
    self.finished_at = None
    self.log_count = 0
    self.last_log_line = ""

  def get_stage(self, key: str) -> UpdateStage | None:
    for st in self.stages:
      if st.key == key:
        return st
    return None

  def apply_stage(self, key: str, status: str, detail: str = "", *, now: float | None = None) -> None:
    stage = self.get_stage(key)
    if stage is None:
      return
    ts = time.monotonic() if now is None else now
    if status == "running":
      stage.started_at, stage.elapsed_s = ts, None
      stage.status, stage.detail = "running", detail
      self.headline = f"正在{stage.label}…"
    elif status in ("done", "skipped", "error"):
      if stage.started_at is not None:
        stage.elapsed_s = max(0.0, ts - stage.started_at)
      stage.status, stage.detail = status, detail
      if status == "error":
        self.failed_stage_key = key
    else:
      stage.status, stage.detail = status, detail

  def mark_done(self, version: str = "", *, now: float | None = None) -> None:
    ts = time.monotonic() if now is None else now
    for st in self.stages:
      if st.status == "running":
        if st.started_at is not None:
          st.elapsed_s = max(0.0, ts - st.started_at)
        st.status = "done"
      elif st.status == "pending":
        st.status = "skipped"
    self.phase = "done"
    self.version = version.strip()
    self.finished_at = ts
    self.headline = self.copy.done_with_version_fmt.format(version=self.version) if self.version else self.copy.done_headline

  def mark_failed(self, error_message: str, stage_key: str = "", *, now: float | None = None) -> None:
    ts = time.monotonic() if now is None else now
    target_key = stage_key or self.failed_stage_key
    if not target_key:
      for st in self.stages:
        if st.status == "running":
          target_key = st.key
          break
    if target_key:
      target = self.get_stage(target_key)
      if target is not None:
        if target.started_at is not None and target.elapsed_s is None:
          target.elapsed_s = max(0.0, ts - target.started_at)
        target.status = "error"
        self.failed_stage_key = target_key
    self.phase = "failed"
    self.finished_at = ts
    self.error_message = summarize_error_text(error_message, empty_fallback=self.copy.empty_error_text)
    failed_stage = self.get_stage(self.failed_stage_key)
    self.headline = self.copy.failed_stage_fmt.format(label=failed_stage.label) if failed_stage else self.copy.failed_headline

  def elapsed_seconds(self, *, now: float | None = None) -> float:
    end = self.finished_at if self.finished_at is not None else (time.monotonic() if now is None else now)
    return max(0.0, end - self.started_at)

  def progress_fraction(self) -> float:
    total = len(self.stages)
    if total == 0:
      return 0.0
    if self.phase == "done":
      return 1.0
    score = 0.0
    for st in self.stages:
      if st.status in ("done", "skipped"):
        score += 1.0
      elif st.status == "running":
        score += 0.45
      elif st.status == "error":
        score += 0.25
    return max(0.0, min(1.0, score / total))

  def counter_text(self) -> str:
    total = len(self.stages)
    if self.phase == "done":
      return "全部完成"
    if self.phase == "failed":
      for idx, st in enumerate(self.stages, start=1):
        if st.key == self.failed_stage_key:
          return f"第 {idx} / {total} 步中断"
      return "已中断"
    for idx, st in enumerate(self.stages, start=1):
      if st.status == "running":
        return f"第 {idx} / {total} 步"
    completed = sum(1 for st in self.stages if st.status in ("done", "skipped"))
    return f"第 {min(total, completed + 1)} / {total} 步"

class UpdateReporter:
  """供更新工作线程向界面队列发送结构化事件的轻量上报器。"""

  def __init__(self, event_queue: queue.Queue[tuple[str, Any]], cancel_event: threading.Event) -> None:
    self._q = event_queue
    self._cancel = cancel_event

  def is_cancelled(self) -> bool:
    return self._cancel.is_set()

  def stage(self, key: str, status: str, detail: str = "") -> None:
    self._q.put(("stage", (key, status, detail)))

  def status(self, text: str) -> None:
    self._q.put(("status", str(text)))

  def log(self, line: str) -> None:
    self._q.put(("log", str(line)))

  def done(self, version: str = "") -> None:
    self._q.put(("done", str(version or "")))

  def failed(self, error_message: str, stage_key: str = "") -> None:
    self._q.put(("failed", (str(error_message or ""), str(stage_key or ""))))
