"""PhanesDB 独立更新进度窗口 (tools/update_window.py).

纯 Python 标准库实现（零第三方依赖），在独立 pythonw 进程中替代默认黑框控制台：
- 主题派生委托 tools/update_window_theme.py，状态模型委托 tools/update_window_model.py
- 展示 6 步清晰进度、实时秒表、动态流动进度条与可折叠实时日志抽屉（错误自动展开）
- 更新期间关闭触发内联二次确认；成功短暂展示版本与耗时后自动重启；失败提供重试、打开/复制日志
"""

from __future__ import annotations

import os
import queue
import subprocess
import threading
import time
from typing import Any, Callable

try:
  from .update_window_model import (BOOTSTRAP_STAGE_DEFS, BOOTSTRAP_WINDOW_COPY, DEFAULT_STAGE_DEFS,
    ProgressWindowCopy, STATUS_LABELS, UPDATE_WINDOW_COPY, UpdateReporter, UpdateStage, UpdateState,
    format_elapsed, format_step_duration, summarize_error_text)
  from .update_window_theme import UpdaterTheme, load_updater_theme
except ImportError:
  from update_window_model import (  # type: ignore[no-redef]
    BOOTSTRAP_STAGE_DEFS, BOOTSTRAP_WINDOW_COPY, DEFAULT_STAGE_DEFS, ProgressWindowCopy, STATUS_LABELS,
    UPDATE_WINDOW_COPY, UpdateReporter, UpdateStage, UpdateState, format_elapsed, format_step_duration,
    summarize_error_text,
  )
  from update_window_theme import UpdaterTheme, load_updater_theme  # type: ignore[no-redef]

__all__ = [
  "BOOTSTRAP_STAGE_DEFS", "BOOTSTRAP_WINDOW_COPY", "DEFAULT_STAGE_DEFS", "ProgressWindowCopy", "STATUS_LABELS",
  "UPDATE_WINDOW_COPY", "UpdaterTheme", "UpdateReporter", "UpdateStage", "UpdateState",
  "format_elapsed", "format_step_duration", "load_updater_theme", "run_updater_gui", "summarize_error_text",
]

MAX_LOG_LINES = 1500
TICK_MS = 60
RELAUNCH_DELAY_SEC = 2.0

def _enable_dpi_awareness() -> None:
  if os.name != "nt":
    return
  import ctypes

  try:
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    return
  except Exception:
    pass
  try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
  except Exception:
    pass

def _get_top_hwnd(tk_root: Any) -> int:
  if os.name != "nt":
    return 0
  import ctypes

  try:
    child_hwnd = int(tk_root.winfo_id())
    return int(ctypes.windll.user32.GetParent(child_hwnd)) or child_hwnd
  except Exception:
    return 0

def _apply_win10_frameless_polish(tk_root: Any, is_dark: bool) -> int:
  """恢复任务栏图标、Alt+Tab 列表项与阴影，同时保持无边框现代观感。"""
  hwnd = _get_top_hwnd(tk_root)
  if not hwnd or os.name != "nt":
    return 0
  import ctypes

  try:
    user32 = ctypes.windll.user32
    ex_style = (user32.GetWindowLongW(hwnd, -20) & ~0x00000080) | 0x00040000  # 去 TOOLWINDOW，加 APPWINDOW
    user32.SetWindowLongW(hwnd, -20, ex_style)
    get_cls = getattr(user32, "GetClassLongPtrW", user32.GetClassLongW)
    set_cls = getattr(user32, "SetClassLongPtrW", user32.SetClassLongW)
    set_cls(hwnd, -26, get_cls(hwnd, -26) | 0x00020000)  # CS_DROPSHADOW
    user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0027)
    user32.ShowWindow(hwnd, 0)
    user32.ShowWindow(hwnd, 5)
    try:
      dark_val = ctypes.c_int(1 if is_dark else 0)
      ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_val), ctypes.sizeof(dark_val))
    except Exception:
      pass
  except Exception:
    pass
  return hwnd

def _minimize_hwnd(tk_root: Any, hwnd: int) -> None:
  if os.name == "nt" and hwnd:
    try:
      import ctypes

      ctypes.windll.user32.ShowWindow(hwnd, 6)
      return
    except Exception:
      pass
  try:
    tk_root.overrideredirect(False)
    tk_root.iconify()
  except Exception:
    pass

def _open_log_file(log_file: str) -> None:
  if not log_file:
    return
  try:
    if os.path.isfile(log_file):
      if os.name == "nt":
        os.startfile(log_file)  # type: ignore[attr-defined]
      else:
        subprocess.Popen(["xdg-open", log_file], close_fds=True)
    elif os.path.isdir(os.path.dirname(log_file)) and os.name == "nt":
      os.startfile(os.path.dirname(log_file))  # type: ignore[attr-defined]
  except Exception:
    pass

def _draw_stage_icon(canvas: Any, theme: UpdaterTheme, status: str, tick: int, px: Callable[[float], int]) -> None:
  canvas.delete("all")
  cx = cy = px(18) / 2.0
  if status == "done":
    r = px(6.5)
    canvas.create_oval(cx - r, cy - r, cx + r, cy + r, fill=theme.success, outline="")
    canvas.create_line(cx - px(3), cy + px(0.2), cx - px(0.8), cy + px(2.5), cx + px(3.5), cy - px(2.3),
      fill=theme.bg, width=max(1, px(1.6)), capstyle="round", joinstyle="round")
  elif status == "skipped":
    canvas.create_line(cx - px(3.5), cy, cx + px(3.5), cy, fill=theme.text_muted, width=max(1, px(1.5)), capstyle="round")
  elif status == "error":
    r = px(6.5)
    canvas.create_oval(cx - r, cy - r, cx + r, cy + r, fill=theme.danger, outline="")
    canvas.create_line(cx - px(2.6), cy - px(2.6), cx + px(2.6), cy + px(2.6),
      fill=theme.bg, width=max(1, px(1.6)), capstyle="round")
    canvas.create_line(cx + px(2.6), cy - px(2.6), cx - px(2.6), cy + px(2.6),
      fill=theme.bg, width=max(1, px(1.6)), capstyle="round")
  elif status == "running":
    ring_r = px(5.2 + 2.2 * abs(((tick % 20) / 20.0) - 0.5) * 2.0)
    canvas.create_oval(cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r, outline=theme.accent_soft, width=max(1, px(1.2)))
    dot_r = px(3.4)
    canvas.create_oval(cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r, fill=theme.accent, outline="")
  else:
    r = px(4.5)
    canvas.create_oval(cx - r, cy - r, cx + r, cy + r, outline=theme.border, width=max(1, px(1.3)))

def _draw_progress_bar(canvas: Any, theme: UpdaterTheme, state: UpdateState, flags: dict[str, Any],
  fallback_w: int, bar_h: int, px: Callable[[float], int]) -> None:
  canvas.delete("all")
  w = max(1, canvas.winfo_width() or fallback_w)
  canvas.create_rectangle(0, 0, w, bar_h, fill=theme.track, outline="")
  target = state.progress_fraction()
  cur = flags["displayed_progress"] + (target - flags["displayed_progress"]) * 0.22
  cur = target if abs(target - cur) < 0.002 else cur
  flags["displayed_progress"] = cur
  fill_color = theme.success if state.phase == "done" else (theme.danger if state.phase == "failed" else theme.accent)
  fill_w = max(0, int(round(w * cur)))
  if fill_w > 0:
    canvas.create_rectangle(0, 0, fill_w, bar_h, fill=fill_color, outline="")
  if state.phase == "running":
    seg_w = max(px(46), int(w * 0.22))
    pos = int((flags["anim_tick"] * px(6)) % (w + seg_w)) - seg_w
    x1, x2 = max(0, pos), min(max(fill_w, px(54)), pos + seg_w)
    if x2 > x1:
      canvas.create_rectangle(x1, 0, x2, bar_h, fill=theme.accent_soft, outline="")

def run_updater_gui(
  project_root: str,
  log_file: str,
  worker_fn: Callable[[UpdateReporter], None],
  relaunch_fn: Callable[[], None] | None = None,
  *,
  auto_relaunch: bool = True,
  stage_defs: tuple[tuple[str, str], ...] | None = None,
  window_copy: ProgressWindowCopy | None = None,
) -> int:
  """启动无边框独立进度窗口（默认更新文案），返回进程退出码（0 成功 / 1 失败）。"""
  _enable_dpi_awareness()
  import tkinter as tk

  root_dir = os.path.abspath(project_root)
  theme = load_updater_theme(root_dir)
  copy = window_copy or UPDATE_WINDOW_COPY
  state = UpdateState(stage_defs=stage_defs or DEFAULT_STAGE_DEFS, copy=copy)
  event_q: queue.Queue[tuple[str, Any]] = queue.Queue()
  cancel_event = threading.Event()
  log_history: list[str] = []
  result_code = {"value": 1}
  flags: dict[str, Any] = {
    "log_expanded": False, "closing": False, "confirm_close": False, "relaunched": False,
    "relaunch_at": 0.0, "anim_tick": 0, "copy_reset_at": 0.0, "displayed_progress": 0.0,
    "hwnd": 0, "after_id": None, "countdown_lbl": None,
  }

  win = tk.Tk()
  win.title(copy.title)
  win.configure(bg=theme.border)
  win.overrideredirect(True)
  win.resizable(False, False)
  ico_path = os.path.join(root_dir, "host", "phanesdb.ico")
  if os.path.isfile(ico_path):
    try:
      win.iconbitmap(ico_path)
    except Exception:
      pass

  dpi_scale = max(1.0, float(win.winfo_fpixels("1i")) / 96.0)
  try:
    win.tk.call("tk", "scaling", dpi_scale * (96.0 / 72.0))
  except Exception:
    pass

  def px(v: float) -> int:
    return max(1, int(round(v * dpi_scale)))

  font_ui, font_mono = "Microsoft YaHei UI", "Consolas"
  win_w, pad_x, bar_h = px(468), px(22), px(4)
  pos_x = max(0, (win.winfo_screenwidth() - win_w) // 2)
  pos_y = max(0, int((win.winfo_screenheight() - px(420)) * 0.42))
  win.geometry(f"{win_w}x{px(360)}+{pos_x}+{pos_y}")

  outer = tk.Frame(win, bg=theme.bg, bd=0, highlightthickness=0)
  outer.pack(fill="both", expand=True, padx=1, pady=1)

  drag = {"x": 0, "y": 0}

  def _bind_drag(widget: Any) -> None:
    widget.bind("<ButtonPress-1>", lambda e: drag.update(x=e.x_root - win.winfo_x(), y=e.y_root - win.winfo_y()))
    widget.bind("<B1-Motion>", lambda e: win.geometry(f"+{e.x_root - drag['x']}+{e.y_root - drag['y']}"))

  def _make_win_btn(parent: Any, glyph: str, cmd: Callable[[], None], *, danger: bool = False) -> tk.Label:
    lbl = tk.Label(parent, text=glyph, bg=theme.bg, fg=theme.text_secondary, font=(font_ui, 10), width=3, cursor="hand2")
    h_bg, h_fg = (theme.danger, theme.btn_text) if danger else (theme.hover, theme.text_primary)
    lbl.bind("<Enter>", lambda _e: lbl.configure(bg=h_bg, fg=h_fg))
    lbl.bind("<Leave>", lambda _e: lbl.configure(bg=theme.bg, fg=theme.text_secondary))
    lbl.bind("<Button-1>", lambda _e: cmd())
    return lbl

  def _make_action_btn(parent: Any, text: str, cmd: Callable[[], None], *, primary: bool = False) -> tk.Frame:
    bg_n, bg_h = (theme.accent, theme.accent_soft) if primary else (theme.card, theme.hover)
    fg_n = theme.btn_text if primary else theme.text_primary
    box = tk.Frame(parent, bg=theme.accent if primary else theme.border)
    lbl = tk.Label(box, text=text, bg=bg_n, fg=fg_n, font=(font_ui, 9, "bold" if primary else "normal"),
      padx=px(14), pady=px(5), cursor="hand2")
    lbl.pack(padx=1, pady=1)
    lbl.bind("<Enter>", lambda _e: lbl.configure(bg=bg_h))
    lbl.bind("<Leave>", lambda _e: lbl.configure(bg=bg_n))
    lbl.bind("<Button-1>", lambda _e: cmd())
    return box

  def _force_close() -> None:
    if flags["closing"]:
      return
    flags["closing"] = True
    cancel_event.set()
    if flags["after_id"] is not None:
      try:
        win.after_cancel(flags["after_id"])
      except Exception:
        pass
      flags["after_id"] = None
    try:
      win.destroy()
    except Exception:
      pass

  def _request_close() -> None:
    if state.phase == "running":
      flags["confirm_close"] = True
      _sync_footer()
      _refresh_geometry()
      return
    if state.phase == "done":
      result_code["value"] = 0
    _force_close()

  # 顶部标题栏
  header = tk.Frame(outer, bg=theme.bg, height=px(44))
  header.pack(fill="x", padx=pad_x, pady=(px(16), 0))
  _bind_drag(header)
  brand_dot = tk.Canvas(header, width=px(10), height=px(10), bg=theme.bg, highlightthickness=0, bd=0)
  brand_dot.pack(side="left", pady=(px(2), 0))
  brand_dot.create_oval(px(1), px(1), px(9), px(9), fill=theme.accent, outline="")
  _bind_drag(brand_dot)
  title_lbl = tk.Label(header, text=copy.title, bg=theme.bg, fg=theme.text_primary, font=(font_ui, 11, "bold"))
  title_lbl.pack(side="left", padx=(px(8), 0))
  _bind_drag(title_lbl)
  _make_win_btn(header, "×", _request_close, danger=True).pack(side="right", padx=(px(2), 0))
  _make_win_btn(header, "−", lambda: _minimize_hwnd(win, flags["hwnd"])).pack(side="right", padx=(px(6), 0))
  timer_lbl = tk.Label(header, text="00:00", bg=theme.bg, fg=theme.text_muted, font=(font_mono, 9))
  timer_lbl.pack(side="right", padx=(0, px(6)), pady=(px(1), 0))
  _bind_drag(timer_lbl)

  # 状态副标题与进度条
  sub_row = tk.Frame(outer, bg=theme.bg)
  sub_row.pack(fill="x", padx=pad_x, pady=(px(6), px(12)))
  _bind_drag(sub_row)
  headline_lbl = tk.Label(sub_row, text=state.headline, bg=theme.bg, fg=theme.text_secondary, font=(font_ui, 9), anchor="w")
  headline_lbl.pack(side="left", fill="x", expand=True)
  _bind_drag(headline_lbl)
  counter_lbl = tk.Label(sub_row, text=state.counter_text(), bg=theme.bg, fg=theme.text_muted, font=(font_ui, 8), anchor="e")
  counter_lbl.pack(side="right")
  _bind_drag(counter_lbl)
  bar_canvas = tk.Canvas(outer, height=bar_h, bg=theme.bg, highlightthickness=0, bd=0)
  bar_canvas.pack(fill="x", padx=pad_x)

  # 6 步清单卡片
  card_outer = tk.Frame(outer, bg=theme.border)
  card_outer.pack(fill="x", padx=pad_x, pady=(px(16), 0))
  card = tk.Frame(card_outer, bg=theme.card)
  card.pack(fill="x", padx=1, pady=1)
  stage_rows: dict[str, tuple[tk.Canvas, tk.Label, tk.Label]] = {}
  for idx, st in enumerate(state.stages):
    row = tk.Frame(card, bg=theme.card)
    row.pack(fill="x", padx=px(14), pady=(px(9) if idx == 0 else px(6), px(9) if idx == len(state.stages) - 1 else px(6)))
    icon_c = tk.Canvas(row, width=px(18), height=px(18), bg=theme.card, highlightthickness=0, bd=0)
    icon_c.pack(side="left")
    name_lbl = tk.Label(row, text=st.label, bg=theme.card, fg=theme.text_secondary, font=(font_ui, 9), anchor="w")
    name_lbl.pack(side="left", padx=(px(8), 0))
    stat_lbl = tk.Label(row, text=st.display_status(), bg=theme.card, fg=theme.text_muted, font=(font_ui, 8), anchor="e")
    stat_lbl.pack(side="right")
    stage_rows[st.key] = (icon_c, name_lbl, stat_lbl)
    if idx < len(state.stages) - 1:
      tk.Frame(card, bg=theme.divider, height=1).pack(fill="x", padx=px(14))

  # 日志折叠开关与抽屉
  log_toggle_row = tk.Frame(outer, bg=theme.bg)
  log_toggle_row.pack(fill="x", padx=pad_x, pady=(px(14), px(6)))
  log_toggle_lbl = tk.Label(log_toggle_row, text="▸ 查看详细日志", bg=theme.bg, fg=theme.text_secondary, font=(font_ui, 8), cursor="hand2")
  log_toggle_lbl.pack(side="left")
  log_preview_lbl = tk.Label(log_toggle_row, text="", bg=theme.bg, fg=theme.text_muted, font=(font_mono, 8), anchor="e")
  log_preview_lbl.pack(side="right", fill="x", expand=True, padx=(px(12), 0))

  log_drawer_outer = tk.Frame(outer, bg=theme.border)
  log_drawer = tk.Frame(log_drawer_outer, bg=theme.log_bg)
  log_drawer.pack(fill="both", expand=True, padx=1, pady=1)
  log_scroll = tk.Scrollbar(log_drawer, orient="vertical")
  log_text = tk.Text(log_drawer, bg=theme.log_bg, fg=theme.text_secondary, insertbackground=theme.text_primary,
    selectbackground=theme.hover, selectforeground=theme.text_primary, font=(font_mono, 8), relief="flat", bd=0,
    highlightthickness=0, wrap="word", height=10, yscrollcommand=log_scroll.set, state="disabled")
  log_scroll.configure(command=log_text.yview)
  log_scroll.pack(side="right", fill="y")
  log_text.pack(side="left", fill="both", expand=True, padx=(px(8), px(4)), pady=px(6))
  footer_wrap = tk.Frame(outer, bg=theme.bg)

  def _refresh_geometry() -> None:
    win.update_idletasks()
    target_h = outer.winfo_reqheight() + 2
    win.geometry(f"{win_w}x{max(px(320), target_h)}+{win.winfo_x()}+{win.winfo_y()}")

  def _set_log_expanded(expanded: bool) -> None:
    if flags["log_expanded"] == expanded:
      return
    flags["log_expanded"] = expanded
    if expanded:
      log_toggle_lbl.configure(text="▾ 收起详细日志")
      log_preview_lbl.configure(text="")
      kw: dict[str, Any] = {"fill": "both", "expand": True, "padx": pad_x, "pady": (0, px(12))}
      if footer_wrap.winfo_ismapped():
        kw["before"] = footer_wrap
      log_drawer_outer.pack(**kw)
    else:
      log_toggle_lbl.configure(text="▸ 查看详细日志")
      log_drawer_outer.pack_forget()
    _refresh_geometry()

  log_toggle_lbl.bind("<Button-1>", lambda _e: _set_log_expanded(not flags["log_expanded"]))
  log_toggle_lbl.bind("<Enter>", lambda _e: log_toggle_lbl.configure(fg=theme.text_primary))
  log_toggle_lbl.bind("<Leave>", lambda _e: log_toggle_lbl.configure(fg=theme.text_secondary))

  def _append_log(line: str) -> None:
    clean = str(line).rstrip("\r\n")
    if not clean:
      return
    state.log_count += 1
    state.last_log_line = clean
    log_history.append(clean)
    if len(log_history) > MAX_LOG_LINES:
      del log_history[: len(log_history) - MAX_LOG_LINES]
    at_bottom = log_text.yview()[1] >= 0.96
    log_text.configure(state="normal")
    log_text.insert("end", clean + "\n")
    line_count = int(log_text.index("end-1c").split(".")[0])
    if line_count > MAX_LOG_LINES:
      log_text.delete("1.0", f"{line_count - MAX_LOG_LINES + 1}.0")
    log_text.configure(state="disabled")
    if at_bottom:
      log_text.see("end")

  def _done_tip() -> str:
    remain = max(0, int(round(flags["relaunch_at"] - time.monotonic() + 0.4)))
    return copy.auto_action_fmt.format(elapsed=format_step_duration(state.elapsed_seconds()), remain=remain)

  def _trigger_relaunch() -> None:
    if flags["relaunched"]:
      return
    flags["relaunched"] = True
    result_code["value"] = 0
    if relaunch_fn is not None:
      try:
        relaunch_fn()
      except Exception as ex:
        _append_log(f"[重启失败] {ex}")
        flags["relaunched"] = False
        state.mark_failed(copy.auto_action_failed_fmt.format(error=ex))
        _sync_all()
        _sync_footer()
        _refresh_geometry()
        return
    _force_close()

  def _copy_logs() -> None:
    try:
      win.clipboard_clear()
      win.clipboard_append("\n".join(log_history))
      flags["copy_reset_at"] = time.monotonic() + 1.6
      _sync_footer()
    except Exception:
      pass

  def _start_worker() -> None:
    cancel_event.clear()
    state.reset()
    flags.update(confirm_close=False, relaunched=False, relaunch_at=0.0, displayed_progress=0.0)
    log_history.clear()
    log_text.configure(state="normal")
    log_text.delete("1.0", "end")
    log_text.configure(state="disabled")
    _sync_all()
    _sync_footer()
    _refresh_geometry()
    reporter = UpdateReporter(event_q, cancel_event)

    def _run() -> None:
      try:
        worker_fn(reporter)
      except Exception as ex:
        reporter.failed(str(ex))

    threading.Thread(target=_run, daemon=True).start()

  def _sync_all() -> None:
    headline_lbl.configure(text=state.headline,
      fg=theme.danger if state.phase == "failed" else (theme.success if state.phase == "done" else theme.text_secondary))
    counter_lbl.configure(text=state.counter_text())
    timer_lbl.configure(text=format_elapsed(state.elapsed_seconds()))
    if not flags["log_expanded"] and state.last_log_line and state.phase == "running":
      s = state.last_log_line
      log_preview_lbl.configure(text=s if len(s) <= 40 else s[:39].rstrip() + "…")
    else:
      log_preview_lbl.configure(text="")
    for st in state.stages:
      icon_c, name_lbl, stat_lbl = stage_rows[st.key]
      _draw_stage_icon(icon_c, theme, st.status, flags["anim_tick"], px)
      fg_map = {"running": (theme.text_primary, theme.accent, "bold"), "done": (theme.text_primary, theme.success, "normal"),
        "error": (theme.danger, theme.danger, "bold"), "skipped": (theme.text_muted, theme.text_muted, "normal")}
      n_fg, s_fg, weight = fg_map.get(st.status, (theme.text_secondary, theme.text_muted, "normal"))
      name_lbl.configure(fg=n_fg, font=(font_ui, 9, weight))
      stat_lbl.configure(fg=s_fg, text=st.display_status())

  def _sync_footer() -> None:
    flags["countdown_lbl"] = None
    for child in footer_wrap.winfo_children():
      child.destroy()
    if flags["confirm_close"] and state.phase == "running":
      box = tk.Frame(footer_wrap, bg=theme.border)
      box.pack(fill="x", padx=pad_x, pady=(0, px(16)))
      inner = tk.Frame(box, bg=theme.danger_bg)
      inner.pack(fill="x", padx=1, pady=1)
      tk.Label(inner, text=copy.close_confirm_text, bg=theme.danger_bg,
        fg=theme.text_primary, font=(font_ui, 8), anchor="w").pack(fill="x", padx=px(12), pady=(px(9), px(6)))
      btns = tk.Frame(inner, bg=theme.danger_bg)
      btns.pack(fill="x", padx=px(12), pady=(0, px(9)))
      _make_action_btn(btns, copy.continue_btn_text, lambda: (flags.__setitem__("confirm_close", False), _sync_footer(), _refresh_geometry()),
        primary=True).pack(side="right", padx=(px(8), 0))
      _make_action_btn(btns, "仍然关闭", _force_close).pack(side="right")
      footer_wrap.pack(fill="x", pady=(px(4), 0))
      return
    if state.phase == "failed":
      err_box = tk.Frame(footer_wrap, bg=theme.border)
      err_box.pack(fill="x", padx=pad_x, pady=(0, px(10)))
      err_inner = tk.Frame(err_box, bg=theme.danger_bg)
      err_inner.pack(fill="x", padx=1, pady=1)
      tk.Label(err_inner, text=state.error_message, bg=theme.danger_bg, fg=theme.danger, font=(font_ui, 8),
        anchor="w", justify="left", wraplength=win_w - pad_x * 2 - px(24)).pack(fill="x", padx=px(12), pady=px(8))
      btns = tk.Frame(footer_wrap, bg=theme.bg)
      btns.pack(fill="x", padx=pad_x, pady=(0, px(16)))
      copy_text = "已复制" if time.monotonic() < flags["copy_reset_at"] else "复制日志"
      _make_action_btn(btns, "重试", _start_worker, primary=True).pack(side="right", padx=(px(8), 0))
      _make_action_btn(btns, "打开日志", lambda: _open_log_file(log_file)).pack(side="right", padx=(px(8), 0))
      _make_action_btn(btns, copy_text, _copy_logs).pack(side="right", padx=(px(8), 0))
      _make_action_btn(btns, "关闭", _force_close).pack(side="left")
      footer_wrap.pack(fill="x", pady=(px(2), 0))
      return
    if state.phase == "done":
      btns = tk.Frame(footer_wrap, bg=theme.bg)
      btns.pack(fill="x", padx=pad_x, pady=(0, px(16)))
      if auto_relaunch and relaunch_fn is not None:
        tip_lbl = tk.Label(btns, text=_done_tip(), bg=theme.bg, fg=theme.text_muted, font=(font_ui, 8), anchor="w")
        tip_lbl.pack(side="left")
        flags["countdown_lbl"] = tip_lbl
        _make_action_btn(btns, copy.auto_action_btn_text, _trigger_relaunch, primary=True).pack(side="right")
      else:
        tk.Label(btns, text=copy.done_manual_fmt.format(elapsed=format_step_duration(state.elapsed_seconds())),
          bg=theme.bg, fg=theme.text_muted, font=(font_ui, 8), anchor="w").pack(side="left")
        _make_action_btn(btns, "完成", _force_close, primary=True).pack(side="right")
      footer_wrap.pack(fill="x", pady=(px(2), 0))
      return
    footer_wrap.pack_forget()

  def _drain_events() -> None:
    while True:
      try:
        kind, payload = event_q.get_nowait()
      except queue.Empty:
        break
      if kind == "stage":
        state.apply_stage(*payload)
      elif kind == "status":
        state.headline = str(payload)
      elif kind == "log":
        _append_log(str(payload))
      elif kind == "done":
        state.mark_done(str(payload or ""))
        result_code["value"] = 0
        flags["confirm_close"] = False
        if auto_relaunch and relaunch_fn is not None:
          flags["relaunch_at"] = time.monotonic() + RELAUNCH_DELAY_SEC
        _sync_footer()
        _refresh_geometry()
      elif kind == "failed":
        state.mark_failed(payload[0], payload[1])
        result_code["value"] = 1
        flags["confirm_close"] = False
        _set_log_expanded(True)
        _sync_footer()
        _refresh_geometry()

  def _tick() -> None:
    if flags["closing"] or not win.winfo_exists():
      return
    flags["anim_tick"] += 1
    _drain_events()
    _sync_all()
    _draw_progress_bar(bar_canvas, theme, state, flags, win_w - pad_x * 2, bar_h, px)
    if flags["copy_reset_at"] and time.monotonic() >= flags["copy_reset_at"]:
      flags["copy_reset_at"] = 0.0
      if state.phase == "failed":
        _sync_footer()
    if state.phase == "done" and auto_relaunch and relaunch_fn is not None:
      if flags["countdown_lbl"] is not None:
        try:
          flags["countdown_lbl"].configure(text=_done_tip())
        except Exception:
          pass
      if time.monotonic() >= flags["relaunch_at"]:
        _trigger_relaunch()
        return
    if not flags["closing"]:
      flags["after_id"] = win.after(TICK_MS, _tick)

  win.bind("<Escape>", lambda _e: _request_close())
  win.bind("<Return>", lambda _e: (_trigger_relaunch() if (auto_relaunch and relaunch_fn) else _force_close())
    if state.phase == "done" else (_start_worker() if state.phase == "failed" else None))
  win.protocol("WM_DELETE_WINDOW", _request_close)
  win.update_idletasks()
  flags["hwnd"] = _apply_win10_frameless_polish(win, theme.is_dark)
  _refresh_geometry()
  _start_worker()
  flags["after_id"] = win.after(TICK_MS, _tick)
  win.mainloop()
  return int(result_code["value"])
