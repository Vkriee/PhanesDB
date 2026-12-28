"""从默认前端主题预设与 Token 注册表自动生成 C# 宿主出厂默认色常量 (host/ThemeDefaults.cs)。

单一真相源：直接读取 ui/src/theme/presets/dark.json 与 ui/src/theme/tokenRegistry.ts，
按与 ui/src/theme/colorMath.ts 一致的 CSS Color 5 sRGB 预乘混合与 alpha-over 合成算法求值，
杜绝在 C# 宿主内手工维护第二份默认色值。
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Callable

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PRESET_REL = Path("ui/src/theme/presets/dark.json")
TOKEN_REGISTRY_REL = Path("ui/src/theme/tokenRegistry.ts")
HOST_THEME_DEFAULTS_REL = Path("host/ThemeDefaults.cs")

_ENTRY_BLOCK_RE = re.compile(r"\{[^{}]*\bname\s*:\s*['\"](--[a-zA-Z0-9_-]+)['\"][^{}]*\}", re.DOTALL)
_DERIVE_RE = re.compile(r"\bderive\s*:\s*['\"]([^'\"]+)['\"]")
_DERIVE_LIGHT_RE = re.compile(r"\bderiveLight\s*:\s*['\"]([^'\"]+)['\"]")
_HEX_RE = re.compile(r"^#([0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_PCT_TOKEN_RE = re.compile(r"^(-?\d+(?:\.\d+)?)%$")
_C_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"(?m)//[^\n]*")


@dataclass(frozen=True)
class Rgba:
    r: float
    g: float
    b: float
    a: float = 1.0


@dataclass(frozen=True)
class HostThemeDefaultsData:
    preset_id: str
    is_dark_mode: bool
    window_bg: tuple[int, int, int]
    tray_bg: tuple[int, int, int]
    tray_border: tuple[int, int, int]
    tray_hover: tuple[int, int, int]
    tray_fg: tuple[int, int, int]
    tray_danger: tuple[int, int, int]
    dark_canvas: tuple[int, int, int]
    dark_ink: tuple[int, int, int]
    dark_danger: tuple[int, int, int]
    light_canvas: tuple[int, int, int]
    light_ink: tuple[int, int, int]
    light_danger: tuple[int, int, int]


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _js_round_byte(val: float) -> int:
    """与 JS Math.round (half-up) 一致的 0..255 取整。"""
    return int(_clamp(math.floor(val + 0.5), 0, 255))


def _to_rgb_tuple(c: Rgba) -> tuple[int, int, int]:
    return (_js_round_byte(c.r), _js_round_byte(c.g), _js_round_byte(c.b))


def _rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


def _alpha_over(fg: Rgba, bg: Rgba) -> Rgba:
    """将半透明前景色叠底到不透明背景色上，返回不透明 sRGB 颜色。"""
    a = _clamp(fg.a, 0.0, 1.0)
    return Rgba(
        r=_clamp(fg.r * a + bg.r * (1.0 - a), 0.0, 255.0),
        g=_clamp(fg.g * a + bg.g * (1.0 - a), 0.0, 255.0),
        b=_clamp(fg.b * a + bg.b * (1.0 - a), 0.0, 255.0),
        a=1.0,
    )


def _parse_simple_color(raw: str) -> Rgba | None:
    s = raw.strip().lower()
    if not s:
        return None
    if s == "transparent":
        return Rgba(0.0, 0.0, 0.0, 0.0)
    m = _HEX_RE.match(s)
    if m:
        hx = m.group(1)
        if len(hx) == 3:
            return Rgba(int(hx[0] * 2, 16), int(hx[1] * 2, 16), int(hx[2] * 2, 16), 1.0)
        if len(hx) == 4:
            return Rgba(int(hx[0] * 2, 16), int(hx[1] * 2, 16), int(hx[2] * 2, 16), int(hx[3] * 2, 16) / 255.0)
        if len(hx) == 6:
            return Rgba(int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16), 1.0)
        if len(hx) == 8:
            return Rgba(int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16), int(hx[6:8], 16) / 255.0)
    rgb_m = re.match(r"^rgba?\(([^)]+)\)$", s)
    if rgb_m:
        inner = rgb_m.group(1).strip()
        parts = [p.strip() for p in inner.split(",")] if "," in inner else re.sub(r"\s*/\s*", " ", inner).split()
        if len(parts) not in (3, 4):
            return None
        ch = [float(p[:-1]) / 100.0 * 255.0 if p.endswith("%") else float(p) for p in parts[:3]]
        a = 1.0
        if len(parts) == 4:
            a = float(parts[3][:-1]) / 100.0 if parts[3].endswith("%") else float(parts[3])
        return Rgba(_clamp(ch[0], 0, 255), _clamp(ch[1], 0, 255), _clamp(ch[2], 0, 255), _clamp(a, 0, 1))
    return None


def _find_matching_paren(text: str, open_idx: int) -> int:
    depth = 0
    for i in range(open_idx, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _split_top_level_commas(expr: str) -> list[str]:
    out: list[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(expr):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append(expr[start:i].strip())
            start = i + 1
    out.append(expr[start:].strip())
    return out


def _expand_vars(expr: str, lookup: Callable[[str], str | None], depth: int = 0) -> str:
    if depth > 16 or "var(" not in expr:
        return expr
    out: list[str] = []
    i = 0
    while i < len(expr):
        pos = expr.find("var(", i)
        if pos < 0:
            out.append(expr[i:])
            break
        out.append(expr[i:pos])
        close = _find_matching_paren(expr, pos + 3)
        if close < 0:
            out.append(expr[pos:])
            break
        inner = expr[pos + 4 : close].strip()
        if "," in inner:
            var_name, fallback = [p.strip() for p in inner.split(",", 1)]
        else:
            var_name, fallback = inner, ""
        resolved = lookup(var_name)
        replacement = resolved if resolved is not None else fallback
        out.append(_expand_vars(replacement, lookup, depth + 1))
        i = close + 1
    return "".join(out)


def _mix_srgb(c1: Rgba, p1_pct: float | None, c2: Rgba, p2_pct: float | None) -> Rgba:
    if p1_pct is None and p2_pct is None:
        p1, p2 = 50.0, 50.0
    elif p1_pct is not None and p2_pct is None:
        p1 = _clamp(p1_pct, 0.0, 100.0)
        p2 = 100.0 - p1
    elif p1_pct is None and p2_pct is not None:
        p2 = _clamp(p2_pct, 0.0, 100.0)
        p1 = 100.0 - p2
    else:
        p1 = _clamp(p1_pct or 0.0, 0.0, 100.0)
        p2 = _clamp(p2_pct or 0.0, 0.0, 100.0)

    total = p1 + p2
    if total <= 0.0:
        return Rgba(0.0, 0.0, 0.0, 0.0)
    alpha_mult = total / 100.0 if total < 100.0 else 1.0
    w1, w2 = p1 / total, p2 / total
    premul_a = c1.a * w1 + c2.a * w2
    out_a = _clamp(premul_a * alpha_mult, 0.0, 1.0)
    if premul_a <= 1e-6 or out_a <= 1e-6:
        return Rgba(0.0, 0.0, 0.0, 0.0)
    return Rgba(
        r=_clamp((c1.r * c1.a * w1 + c2.r * c2.a * w2) / premul_a, 0.0, 255.0),
        g=_clamp((c1.g * c1.a * w1 + c2.g * c2.a * w2) / premul_a, 0.0, 255.0),
        b=_clamp((c1.b * c1.a * w1 + c2.b * c2.a * w2) / premul_a, 0.0, 255.0),
        a=out_a,
    )


def _eval_color_expr(expr: str, lookup: Callable[[str], str | None], depth: int = 0) -> Rgba:
    if depth > 16:
        raise ValueError(f"颜色表达式递归过深: {expr}")
    expanded = _expand_vars(expr, lookup).strip()
    simple = _parse_simple_color(expanded)
    if simple is not None:
        return simple
    if expanded.lower().startswith("color-mix(") and expanded.endswith(")"):
        parts = _split_top_level_commas(expanded[10:-1])
        if len(parts) != 3:
            raise ValueError(f"不支持的 color-mix 参数数量: {expanded}")

        def _parse_arg(arg: str) -> tuple[Rgba, float | None]:
            tokens = arg.strip().split()
            pct: float | None = None
            color_tokens: list[str] = []
            for tok in tokens:
                pm = _PCT_TOKEN_RE.match(tok)
                if pm:
                    pct = float(pm.group(1))
                else:
                    color_tokens.append(tok)
            color_str = " ".join(color_tokens).strip()
            return _eval_color_expr(color_str, lookup, depth + 1), pct

        c1, p1 = _parse_arg(parts[1])
        c2, p2 = _parse_arg(parts[2])
        return _mix_srgb(c1, p1, c2, p2)
    raise ValueError(f"无法求值颜色表达式: {expanded}")


def parse_token_registry_derives(registry_path: Path) -> dict[str, tuple[str, str | None]]:
    """从 ui/src/theme/tokenRegistry.ts 提取每个 token 的 (derive, deriveLight)。"""
    raw = registry_path.read_text(encoding="utf-8")
    cleaned = _LINE_COMMENT_RE.sub("", _C_COMMENT_RE.sub("", raw))
    out: dict[str, tuple[str, str | None]] = {}
    for m in _ENTRY_BLOCK_RE.finditer(cleaned):
        block = m.group(0)
        name = m.group(1)
        dm = _DERIVE_RE.search(block)
        if not dm:
            continue
        dlm = _DERIVE_LIGHT_RE.search(block)
        out[name] = (dm.group(1), dlm.group(1) if dlm else None)
    return out


def compute_host_theme_defaults(root: Path) -> HostThemeDefaultsData:
    """读取默认预设与注册表，确定性计算 C# 宿主出厂默认色与锚点色。"""
    preset_path = root / DEFAULT_PRESET_REL
    registry_path = root / TOKEN_REGISTRY_REL
    if not preset_path.is_file():
        raise FileNotFoundError(f"未找到默认主题预设: {preset_path}")
    if not registry_path.is_file():
        raise FileNotFoundError(f"未找到 Token 注册表: {registry_path}")

    preset = json.loads(preset_path.read_text(encoding="utf-8"))
    seed = preset.get("seed")
    if not isinstance(seed, dict):
        raise ValueError(f"默认预设缺少 seed 字段: {preset_path}")

    mode = str(seed.get("mode", "dark")).strip().lower()
    if mode not in ("dark", "light"):
        raise ValueError(f"默认预设 seed.mode 非法: {mode}")
    accent = str(seed.get("accent", "")).strip()
    neutral = str(seed.get("neutral", "")).strip()
    if not _parse_simple_color(accent) or not _parse_simple_color(neutral):
        raise ValueError(f"默认预设种子色非法: accent={accent!r}, neutral={neutral!r}")

    derives = parse_token_registry_derives(registry_path)
    required_tokens = (
        "--pal-canvas",
        "--pal-ink",
        "--pal-danger",
        "--pal-neutral-deep",
        "--pal-neutral-base",
        "--pal-neutral-elevated",
        "--bg-window-solid",
        "--bg-menu",
        "--border-menu",
        "--bg-hover",
        "--text-primary",
        "--status-danger",
    )
    missing = [tok for tok in required_tokens if tok not in derives]
    if missing:
        raise ValueError(f"tokenRegistry.ts 缺少宿主必需 Token: {', '.join(missing)}")

    def _build_lookup(target_mode: str, apply_preset_overrides: bool) -> Callable[[str], str | None]:
        exprs: dict[str, str] = {
            "--seed-accent": accent,
            "--seed-neutral": neutral,
            "--app-bg-opacity": str(preset.get("appBgOpacity", 1.0)),
        }
        for name, (d_dark, d_light) in derives.items():
            exprs[name] = d_light if (target_mode == "light" and d_light) else d_dark
        if apply_preset_overrides and isinstance(preset.get("overrides"), dict):
            for k, v in preset["overrides"].items():
                if isinstance(k, str) and isinstance(v, str):
                    exprs[k] = v
        return exprs.get

    active_lookup = _build_lookup(mode, True)
    dark_lookup = _build_lookup("dark", False)
    light_lookup = _build_lookup("light", False)

    neutral_rgba = _parse_simple_color(neutral)
    assert neutral_rgba is not None
    raw_window = _eval_color_expr(active_lookup("--bg-window-solid") or neutral, active_lookup)
    solid_window = _alpha_over(raw_window, neutral_rgba) if raw_window.a < 0.9995 else Rgba(raw_window.r, raw_window.g, raw_window.b, 1.0)

    raw_tray_bg = _eval_color_expr(active_lookup("--bg-menu") or neutral, active_lookup)
    solid_tray_bg = _alpha_over(raw_tray_bg, solid_window)

    raw_tray_border = _eval_color_expr(active_lookup("--border-menu") or neutral, active_lookup)
    solid_tray_border = _alpha_over(raw_tray_border, solid_tray_bg)

    raw_tray_hover = _eval_color_expr(active_lookup("--bg-hover") or neutral, active_lookup)
    solid_tray_hover = _alpha_over(raw_tray_hover, solid_tray_bg)

    raw_tray_fg = _eval_color_expr(active_lookup("--text-primary") or neutral, active_lookup)
    solid_tray_fg = _alpha_over(raw_tray_fg, solid_tray_bg)

    raw_tray_danger = _eval_color_expr(active_lookup("--status-danger") or neutral, active_lookup)
    solid_tray_danger = _alpha_over(raw_tray_danger, solid_tray_bg)

    return HostThemeDefaultsData(
        preset_id=str(preset.get("id") or "dark"),
        is_dark_mode=(mode == "dark"),
        window_bg=_to_rgb_tuple(solid_window),
        tray_bg=_to_rgb_tuple(solid_tray_bg),
        tray_border=_to_rgb_tuple(solid_tray_border),
        tray_hover=_to_rgb_tuple(solid_tray_hover),
        tray_fg=_to_rgb_tuple(solid_tray_fg),
        tray_danger=_to_rgb_tuple(solid_tray_danger),
        dark_canvas=_to_rgb_tuple(_eval_color_expr(dark_lookup("--pal-canvas") or "", dark_lookup)),
        dark_ink=_to_rgb_tuple(_eval_color_expr(dark_lookup("--pal-ink") or "", dark_lookup)),
        dark_danger=_to_rgb_tuple(_eval_color_expr(dark_lookup("--pal-danger") or "", dark_lookup)),
        light_canvas=_to_rgb_tuple(_eval_color_expr(light_lookup("--pal-canvas") or "", light_lookup)),
        light_ink=_to_rgb_tuple(_eval_color_expr(light_lookup("--pal-ink") or "", light_lookup)),
        light_danger=_to_rgb_tuple(_eval_color_expr(light_lookup("--pal-danger") or "", light_lookup)),
    )


def render_host_theme_defaults_cs(data: HostThemeDefaultsData) -> str:
    """渲染 C# 5 兼容的 host/ThemeDefaults.cs 源码文本。"""

    def _c(rgb: tuple[int, int, int]) -> str:
        return f"Color.FromArgb({rgb[0]}, {rgb[1]}, {rgb[2]})"

    lines = [
        "// @role: 宿主出厂默认主题色常量（构建期由 tools/gen_host_theme_defaults.py 自动生成，禁止手工修改）.",
        "// AUTO-GENERATED from ui/src/theme/presets/dark.json + ui/src/theme/tokenRegistry.ts",
        f"// Source preset: {data.preset_id}",
        "",
        "using System.Drawing;",
        "",
        "namespace PhanesDB",
        "{",
        "    internal static class ThemeDefaults",
        "    {",
        f"        public const bool IsDarkMode = {'true' if data.is_dark_mode else 'false'};",
        "",
        "        // 出厂默认窗口底色与系统托盘菜单色板（与前端 resolveComputedTokens 预合成实色严格一致）.",
        f"        public static readonly Color WindowBg = {_c(data.window_bg)}; // {_rgb_to_hex(data.window_bg)}",
        f"        public static readonly Color TrayBg = {_c(data.tray_bg)}; // {_rgb_to_hex(data.tray_bg)}",
        f"        public static readonly Color TrayBorder = {_c(data.tray_border)}; // {_rgb_to_hex(data.tray_border)}",
        f"        public static readonly Color TrayHover = {_c(data.tray_hover)}; // {_rgb_to_hex(data.tray_hover)}",
        f"        public static readonly Color TrayFg = {_c(data.tray_fg)}; // {_rgb_to_hex(data.tray_fg)}",
        f"        public static readonly Color TrayDanger = {_c(data.tray_danger)}; // {_rgb_to_hex(data.tray_danger)}",
        "",
        "        // 深/浅模式派生基准锚点（来源于 tokenRegistry.ts，供冷启动直读 data/config/theme.json 派生使用）.",
        f"        public static readonly Color DarkCanvas = {_c(data.dark_canvas)}; // {_rgb_to_hex(data.dark_canvas)}",
        f"        public static readonly Color DarkInk = {_c(data.dark_ink)}; // {_rgb_to_hex(data.dark_ink)}",
        f"        public static readonly Color DarkDanger = {_c(data.dark_danger)}; // {_rgb_to_hex(data.dark_danger)}",
        f"        public static readonly Color LightCanvas = {_c(data.light_canvas)}; // {_rgb_to_hex(data.light_canvas)}",
        f"        public static readonly Color LightInk = {_c(data.light_ink)}; // {_rgb_to_hex(data.light_ink)}",
        f"        public static readonly Color LightDanger = {_c(data.light_danger)}; // {_rgb_to_hex(data.light_danger)}",
        "    }",
        "}",
        "",
    ]
    return "\n".join(lines)


def generate_host_theme_defaults(root: Path, *, check: bool = False) -> tuple[bool, Path]:
    """生成或校验 host/ThemeDefaults.cs；返回 (is_up_to_date_or_written, target_path)。"""
    target = root / HOST_THEME_DEFAULTS_REL
    expected = render_host_theme_defaults_cs(compute_host_theme_defaults(root))
    existing = target.read_text(encoding="utf-8") if target.is_file() else None

    if check:
        return (existing == expected, target)

    if existing == expected:
        return (True, target)

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(".cs.tmp")
    tmp_path.write_text(expected, encoding="utf-8", newline="\n")
    os.replace(tmp_path, target)
    return (True, target)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate or verify host/ThemeDefaults.cs from default theme preset.")
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT, help="Repository root directory.")
    parser.add_argument("--check", action="store_true", help="Verify host/ThemeDefaults.cs is up to date without writing.")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    ok, target = generate_host_theme_defaults(root, check=args.check)
    if args.check:
        if not ok:
            print(f"[ERROR] {target} 与默认主题预设或 tokenRegistry.ts 不一致，请运行 tools/gen_host_theme_defaults.py 刷新。", file=sys.stderr)
            return 1
        print(f"[OK] {target} 与默认主题预设及 tokenRegistry.ts 一致。")
        return 0
    print(f"[OK] 已同步生成 {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
