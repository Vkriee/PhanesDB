"""PhanesDB 独立更新窗口主题派生模块 (tools/update_window_theme.py).

纯 Python 标准库实现：冷启动直读 data/config/theme.json（含 .bak 回退）、
ui/src/theme/presets/{dark,light}.json 与 ui/src/theme/tokenRegistry.ts 锚点，
派生与主程序一致的高对比度实色色板（支持跟随系统深浅色与自定义强调色）。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
from typing import Any

_HEX_RE = re.compile(r"^#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})$")
_TOKEN_ANCHOR_RE = re.compile(
  r"name:\s*'(--pal-(?:canvas|ink|success|warning|danger))'[^}]*?"
  r"derive:\s*'(#[0-9a-fA-F]{3,6})'"
  r"(?:[^}]*?deriveLight:\s*'(#[0-9a-fA-F]{3,6})')?",
  re.DOTALL,
)

def _parse_hex(value: Any) -> tuple[int, int, int] | None:
  if not isinstance(value, str):
    return None
  m = _HEX_RE.match(value.strip())
  if not m:
    return None
  h = m.group(1)
  if len(h) == 3:
    h = "".join(ch * 2 for ch in h)
  return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)

def _to_hex(rgb: tuple[int, int, int]) -> str:
  r, g, b = (max(0, min(255, int(round(c)))) for c in rgb)
  return f"#{r:02x}{g:02x}{b:02x}"

def _mix_rgb(a: tuple[int, int, int], ratio_a: float, b: tuple[int, int, int]) -> tuple[int, int, int]:
  t = max(0.0, min(1.0, float(ratio_a)))
  inv = 1.0 - t
  return (int(round(a[0] * t + b[0] * inv)), int(round(a[1] * t + b[1] * inv)), int(round(a[2] * t + b[2] * inv)))

def _rel_luminance(rgb: tuple[int, int, int]) -> float:
  def _lin(c: int) -> float:
    x = c / 255.0
    return x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4

  return 0.2126 * _lin(rgb[0]) + 0.7152 * _lin(rgb[1]) + 0.0722 * _lin(rgb[2])

def _detect_windows_dark_mode() -> bool:
  if os.name != "nt":
    return True
  try:
    import winreg

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
      val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
      return int(val) == 0
  except Exception:
    return True

def _read_json_safe(path: str) -> dict[str, Any] | None:
  try:
    with open(path, "r", encoding="utf-8") as f:
      data = json.load(f)
    return data if isinstance(data, dict) else None
  except Exception:
    return None

def _read_registry_anchors(project_root: str) -> dict[str, tuple[tuple[int, int, int], tuple[int, int, int]]]:
  anchors: dict[str, tuple[tuple[int, int, int], tuple[int, int, int]]] = {}
  reg_path = os.path.join(project_root, "ui", "src", "theme", "tokenRegistry.ts")
  try:
    with open(reg_path, "r", encoding="utf-8") as f:
      src = f.read()
    for name, dark_hex, light_hex in _TOKEN_ANCHOR_RE.findall(src):
      d_rgb = _parse_hex(dark_hex)
      l_rgb = _parse_hex(light_hex) or d_rgb
      if d_rgb and l_rgb:
        anchors[name] = (d_rgb, l_rgb)
  except OSError:
    pass
  return anchors

@dataclass(frozen=True)
class UpdaterTheme:
  is_dark: bool
  bg: str
  surface: str
  card: str
  log_bg: str
  border: str
  divider: str
  hover: str
  track: str
  text_primary: str
  text_secondary: str
  text_muted: str
  accent: str
  accent_soft: str
  btn_text: str
  success: str
  warning: str
  danger: str
  danger_bg: str

def load_updater_theme(project_root: str) -> UpdaterTheme:
  """从项目预设、Token 注册表与用户 theme.json 派生更新窗口配色。"""
  root = os.path.abspath(project_root)
  anchors = _read_registry_anchors(root)

  def _anchor(name: str, is_dark: bool, fb_d: tuple[int, int, int],
    fb_l: tuple[int, int, int]) -> tuple[int, int, int]:
    pair = anchors.get(name)
    return (pair[0] if is_dark else pair[1]) if pair else (fb_d if is_dark else fb_l)

  dark_preset = _read_json_safe(os.path.join(root, "ui", "src", "theme", "presets", "dark.json")) or {}
  light_preset = _read_json_safe(os.path.join(root, "ui", "src", "theme", "presets", "light.json")) or {}
  cfg_path = os.path.join(root, "data", "config", "theme.json")
  user_cfg: dict[str, Any] = {}
  for cand in (cfg_path, cfg_path + ".bak"):
    parsed = _read_json_safe(cand)
    if not parsed:
      continue
    ver = parsed.get("version")
    if isinstance(ver, int) and ver != 1:
      continue
    if isinstance(parsed.get("seed"), dict):
      user_cfg = parsed
      break

  preset_id = str(user_cfg.get("preset") or "").strip().lower()
  seed = user_cfg.get("seed") if isinstance(user_cfg.get("seed"), dict) else {}
  raw_mode = str(seed.get("mode") or "").strip().lower()
  if preset_id == "system":
    is_dark = _detect_windows_dark_mode()
  elif raw_mode in ("light", "dark"):
    is_dark = raw_mode == "dark"
  else:
    is_dark = preset_id != "light"

  base_preset = dark_preset if is_dark else light_preset
  base_seed = base_preset.get("seed") if isinstance(base_preset.get("seed"), dict) else {}

  canvas = _anchor("--pal-canvas", is_dark, (0, 0, 0), (255, 255, 255))
  ink = _anchor("--pal-ink", is_dark, (255, 255, 255), (17, 24, 39))
  success = _anchor("--pal-success", is_dark, (52, 211, 153), (5, 150, 105))
  warning = _anchor("--pal-warning", is_dark, (245, 158, 11), (217, 119, 6))
  danger = _anchor("--pal-danger", is_dark, (239, 68, 68), (220, 38, 38))

  neutral_default = _parse_hex(base_seed.get("neutral")) or (canvas if not is_dark else (14, 14, 17))
  accent_default = _parse_hex(base_seed.get("accent")) or (ink if not is_dark else _mix_rgb(ink, 0.85, canvas))
  neutral = _parse_hex(seed.get("neutral")) or neutral_default
  accent = _parse_hex(seed.get("accent")) or accent_default

  if is_dark:
    bg = _mix_rgb(neutral, 0.86, canvas)
    surface = neutral
    card = _mix_rgb(neutral, 0.96, ink)
    log_bg = _mix_rgb(neutral, 0.72, canvas)
    border, divider = _mix_rgb(ink, 0.11, bg), _mix_rgb(ink, 0.06, bg)
    hover, track = _mix_rgb(ink, 0.08, bg), _mix_rgb(ink, 0.09, bg)
    text_primary = _mix_rgb(ink, 0.95, neutral)
    text_secondary = _mix_rgb(ink, 0.62, neutral)
    text_muted = _mix_rgb(ink, 0.45, neutral)
    accent_soft = _mix_rgb(accent, 0.70, ink)
    danger_bg = _mix_rgb(danger, 0.14, bg)
  else:
    bg = canvas
    surface, card, log_bg = _mix_rgb(ink, 0.02, canvas), _mix_rgb(ink, 0.03, canvas), _mix_rgb(ink, 0.04, canvas)
    border, divider = _mix_rgb(ink, 0.13, canvas), _mix_rgb(ink, 0.07, canvas)
    hover, track = _mix_rgb(ink, 0.06, canvas), _mix_rgb(ink, 0.09, canvas)
    text_primary = _mix_rgb(ink, 0.92, canvas)
    text_secondary = _mix_rgb(ink, 0.60, canvas)
    text_muted = _mix_rgb(ink, 0.46, canvas)
    accent_soft = _mix_rgb(accent, 0.78, canvas)
    danger_bg = _mix_rgb(danger, 0.09, canvas)

  overrides = user_cfg.get("overrides") if isinstance(user_cfg.get("overrides"), dict) else {}

  def _ov(key: str, current: tuple[int, int, int]) -> tuple[int, int, int]:
    return _parse_hex(overrides.get(key)) or current

  bg = _ov("--bg-window-solid", _ov("--dialog-panel-bg", bg))
  card = _ov("--dialog-card-bg", card)
  border = _ov("--dialog-border", border)
  divider = _ov("--dialog-divider", divider)
  text_primary = _ov("--text-primary", text_primary)
  text_secondary = _ov("--text-secondary", text_secondary)
  text_muted = _ov("--text-muted", text_muted)
  accent = _ov("--accent", accent)
  success = _ov("--status-success", success)
  warning = _ov("--status-warning", warning)
  danger = _ov("--status-danger", danger)

  btn_text_rgb = (17, 24, 39) if _rel_luminance(accent) > 0.45 else (255, 255, 255)
  if anchors.get("--pal-ink") and anchors.get("--pal-canvas"):
    dark_ref, light_ref = anchors["--pal-canvas"][0], anchors["--pal-ink"][0]
    btn_text_rgb = _mix_rgb(dark_ref, 0.92, light_ref) if _rel_luminance(accent) > 0.45 else light_ref

  return UpdaterTheme(
    is_dark=is_dark, bg=_to_hex(bg), surface=_to_hex(surface), card=_to_hex(card), log_bg=_to_hex(log_bg),
    border=_to_hex(border), divider=_to_hex(divider), hover=_to_hex(hover), track=_to_hex(track),
    text_primary=_to_hex(text_primary), text_secondary=_to_hex(text_secondary), text_muted=_to_hex(text_muted),
    accent=_to_hex(accent), accent_soft=_to_hex(accent_soft), btn_text=_to_hex(btn_text_rgb),
    success=_to_hex(success), warning=_to_hex(warning), danger=_to_hex(danger), danger_bg=_to_hex(danger_bg),
  )
