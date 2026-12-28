"""PhanesDB 颜色审计底层解析与多语言扫描器 (tools/color_audit_parsers.py)。

提供 sRGB/HSL/Hex/具名色归一化、CIELAB 转换、语义分组启发式与
CSS / Vue / TS / SVG / JSON / C# / Python 源码字面量色值扫描器。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    "white": (255, 255, 255), "black": (0, 0, 0), "red": (255, 0, 0),
    "green": (0, 128, 0), "blue": (0, 0, 255), "yellow": (255, 255, 0),
    "cyan": (0, 255, 255), "aqua": (0, 255, 255), "magenta": (255, 0, 255),
    "fuchsia": (255, 0, 255), "gray": (128, 128, 128), "grey": (128, 128, 128),
    "silver": (192, 192, 192), "maroon": (128, 0, 0), "olive": (128, 128, 0),
    "lime": (0, 255, 0), "teal": (0, 128, 128), "navy": (0, 0, 128),
    "purple": (128, 0, 128), "orange": (255, 165, 0), "pink": (255, 192, 203),
    "gold": (255, 215, 0), "coral": (255, 127, 80), "crimson": (220, 20, 60),
    "indigo": (75, 0, 130), "violet": (238, 130, 238), "ivory": (255, 255, 240),
    "khaki": (240, 230, 140), "salmon": (250, 128, 114), "tomato": (255, 99, 71),
    "wheat": (245, 222, 179), "snow": (255, 250, 250), "linen": (250, 240, 230),
    "beige": (245, 245, 220), "brown": (165, 42, 42), "tan": (210, 180, 140),
    "chocolate": (210, 105, 30), "peru": (205, 133, 63), "sienna": (160, 82, 45),
    "darkred": (139, 0, 0), "darkblue": (0, 0, 139), "darkgreen": (0, 100, 0),
    "darkgray": (169, 169, 169), "darkgrey": (169, 169, 169), "dimgray": (105, 105, 105),
    "lightgray": (211, 211, 211), "lightgrey": (211, 211, 211), "whitesmoke": (245, 245, 245),
    "slategray": (112, 128, 144), "steelblue": (70, 130, 180), "skyblue": (135, 206, 235),
    "dodgerblue": (30, 144, 255), "royalblue": (65, 105, 225), "deepskyblue": (0, 191, 255),
    "lightblue": (173, 216, 230), "lightgreen": (144, 238, 144), "lightyellow": (255, 255, 224),
    "orangered": (255, 69, 0), "darkorange": (255, 140, 0), "hotpink": (255, 105, 180),
    "deeppink": (255, 20, 147), "mediumpurple": (147, 112, 219), "rebeccapurple": (102, 51, 153),
    "turquoise": (64, 224, 208), "aquamarine": (127, 255, 212), "chartreuse": (127, 255, 0),
    "springgreen": (0, 255, 127), "seagreen": (46, 139, 87), "forestgreen": (34, 139, 34),
    "firebrick": (178, 34, 34), "indianred": (205, 92, 92), "goldenrod": (218, 165, 32),
}

COLOR_PROP_HINTS = (
    "color", "background", "border", "outline", "shadow", "fill", "stroke",
    "stop-color", "caret", "accent", "text-decoration", "column-rule", "filter", "backdrop",
)

HEX_RE = re.compile(r"(?<![A-Za-z0-9_-])#([0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{4}|[0-9a-fA-F]{3})(?![0-9a-fA-F_-])")
FUNC_HEAD_RE = re.compile(r"\b(rgba?|hsla?|oklch|oklab)\s*\(", re.IGNORECASE)
NAMED_RE = re.compile(r"\b(" + "|".join(sorted(NAMED_COLORS, key=len, reverse=True)) + r")\b", re.IGNORECASE)
RGB_TRIPLET_DEF_RE = re.compile(r"(--[a-zA-Z0-9_-]+-rgb)\s*:\s*([^;]+);")
RGB_TRIPLET_USE_RE = re.compile(r"var\(\s*(--[a-zA-Z0-9_-]+-rgb)\s*\)")
STYLE_BLOCK_RE = re.compile(r"<style\b[^>]*>(.*?)</style>", re.IGNORECASE | re.DOTALL)
SCRIPT_BLOCK_RE = re.compile(r"<script\b[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL)
TEMPLATE_BLOCK_RE = re.compile(r"<template\b[^>]*>(.*)</template>", re.IGNORECASE | re.DOTALL)
_CS_FROM_ARGB_RE = re.compile(r"\bColor\.(FromArgb|FromRgb)\s*\(([^)]*)\)")
_CS_NAMED_COLOR_RE = re.compile(r"\bColor\.([A-Z][A-Za-z0-9]+)\b")
_CS_HEX_UINT_RE = re.compile(r"(?i)\b0x([0-9a-f]{6,8})u?\b")
_CS_COLOR_CTX_RE = re.compile(
    r"(?i)(color|bg|background|tint|accent|gradient|caption|border|acrylic|mica|brush|pen|titlebar|splash|dwm|backdrop|fallback)"
)
_CS_EXEMPT_NAMED = frozenset({"Transparent", "Empty", "FromArgb", "FromRgb", "FromKnownColor", "FromName"})


@dataclass
class ColorHit:
    file: str
    line: int
    area: str
    context_kind: str
    raw: str
    prop: str
    selector: str
    theme_branch: str
    norm_hex: str
    alpha: float | None
    lab: tuple[float, float, float] | None
    special_tags: list[str]
    suggested_group: str


def line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _strip_c_comments(src: str) -> str:
    return re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), src, flags=re.DOTALL)


def _strip_js_comments(src: str) -> str:
    pat = re.compile(r"(\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`)|/\*.*?\*/|//[^\n]*", re.DOTALL)
    return pat.sub(lambda m: m.group(1) if m.group(1) is not None else "\n" * m.group(0).count("\n"), src)


def _extract_balanced_call(text: str, start: int) -> tuple[str, int]:
    depth, i, n = 0, start, len(text)
    while i < n:
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return text[start : i + 1], i + 1
        i += 1
    return text[start:], n


def srgb_to_lab(r: int, g: int, b: int) -> tuple[float, float, float]:
    def _lin(c: float) -> float:
        c /= 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    rl, gl, bl = _lin(r), _lin(g), _lin(b)
    x = (rl * 0.4124564 + gl * 0.3575761 + bl * 0.1804375) / 0.95047
    y = rl * 0.2126729 + gl * 0.7151522 + bl * 0.0721750
    z = (rl * 0.0193339 + gl * 0.1191920 + bl * 0.9503041) / 1.08883
    _f = lambda t: t ** (1 / 3) if t > 0.008856 else (7.787 * t) + 16 / 116
    fx, fy, fz = _f(x), _f(y), _f(z)
    return (round(116 * fy - 16, 2), round(500 * (fx - fy), 2), round(200 * (fy - fz), 2))


def _hsl_to_rgb(h: float, s: float, l: float) -> tuple[int, int, int]:
    h, s, l = (h % 360.0) / 360.0, max(0.0, min(1.0, s / 100.0)), max(0.0, min(1.0, l / 100.0))
    if s == 0:
        v = round(l * 255)
        return (v, v, v)
    q = l * (1 + s) if l < 0.5 else l + s - l * s
    p = 2 * l - q
    def _hue(t: float) -> float:
        t %= 1.0
        if t < 1 / 6: return p + (q - p) * 6 * t
        if t < 1 / 2: return q
        if t < 2 / 3: return p + (q - p) * (2 / 3 - t) * 6
        return p
    return (round(_hue(h + 1 / 3) * 255), round(_hue(h) * 255), round(_hue(h - 1 / 3) * 255))


def parse_color_rgba(raw: str) -> tuple[int, int, int, float | None] | None:
    s = raw.strip()
    if s.startswith("#"):
        h = s[1:]
        if len(h) in (3, 4):
            a = 1.0 if len(h) == 3 else round(int(h[3] * 2, 16) / 255.0, 3)
            return (int(h[0] * 2, 16), int(h[1] * 2, 16), int(h[2] * 2, 16), a)
        if len(h) in (6, 8):
            a = 1.0 if len(h) == 6 else round(int(h[6:8], 16) / 255.0, 3)
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), a)
        return None
    if s.lower() in NAMED_COLORS:
        r, g, b = NAMED_COLORS[s.lower()]
        return (r, g, b, 1.0)
    m = re.match(r"^(rgba?|hsla?)\s*\((.*)\)$", s, re.IGNORECASE | re.DOTALL)
    if not m:
        return None
    fn, inner = m.group(1).lower(), m.group(2).strip()
    if "var(" in inner:
        nums = re.findall(r"^\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)", inner)
        if fn.startswith("rgb") and nums:
            return (*(min(255, round(float(v))) for v in nums[0]), None)
        return None
    parts = [p.strip() for p in re.split(r"[,/]", inner) if p.strip()]
    if len(parts) == 1:
        parts = [p.strip() for p in inner.split() if p.strip()]
    try:
        if fn.startswith("rgb") and len(parts) >= 3:
            _ch = lambda p: min(255, max(0, round(float(p[:-1]) * 2.55))) if p.endswith("%") else min(255, max(0, round(float(p))))
            a = 1.0 if len(parts) < 4 else (round(float(parts[3][:-1]) / 100.0, 3) if parts[3].endswith("%") else round(float(parts[3]), 3))
            return (_ch(parts[0]), _ch(parts[1]), _ch(parts[2]), a)
        if fn.startswith("hsl") and len(parts) >= 3:
            r, g, b = _hsl_to_rgb(float(re.sub(r"deg$", "", parts[0])), float(parts[1].rstrip("%")), float(parts[2].rstrip("%")))
            a = 1.0 if len(parts) < 4 else (round(float(parts[3][:-1]) / 100.0, 3) if parts[3].endswith("%") else round(float(parts[3]), 3))
            return (r, g, b, a)
    except ValueError:
        return None
    return None


def _detect_theme_branch(selector: str) -> str:
    for key, label in (("theme-light", "light"), (":root", "root")):
        if key in selector:
            return label
    return "default"


def _suggest_group(rel: str, prop: str, selector: str, rgba: tuple[int, int, int, float | None] | None, tags: list[str]) -> str:
    low_sel, low_prop = selector.lower(), prop.lower()
    if rel.startswith("host/"): return "host"
    if rel.startswith("plugins/"): return "plugin"
    if "scrollbar" in low_sel: return "scrollbar"
    if "shadow" in low_prop or "drop-shadow" in low_prop or "multi-shadow" in tags: return "shadow"
    if any(k in low_sel for k in ("danger", "error", "delete", "trash", "warn", "success", "ok", "status", "badge", "log-", "failed", "running", "paused", "star", "fav")):
        return "status"
    if "detail" in rel.lower() or "detail-" in low_sel or "strip" in rel.lower():
        if "border" in low_prop or "outline" in low_prop: return "border"
        return "text" if low_prop in ("color", "fill", "stroke") else "detail"
    if "hunter" in rel.lower(): return "hunter"
    if any(k in low_sel for k in ("backdrop", "overlay", "mask", "scrim", "modal", "tooltip", "hover-preview")): return "overlay"
    if "border" in low_prop or "outline" in low_prop: return "border"
    if rgba:
        r, g, b, a = rgba
        mx, mn = max(r, g, b), min(r, g, b)
        if mx - mn > 48:
            if (r > g + 40 and r > b + 40) or (g > r + 35 and g > b + 20) or (r > 180 and g > 130 and b < 110):
                return "status"
            if b >= r + 30 or (g > 150 and b > 180):
                return "accent"
        if low_prop not in ("color", "caret-color", "fill", "stroke") and a is not None and a < 0.75 and mx < 30:
            return "overlay"
    return "text" if low_prop in ("color", "caret-color", "fill", "stroke") else "surface"


def make_hit(rel: str, line: int, area: str, ctx: str, raw: str, prop: str, selector: str, branch: str, tags: list[str]) -> ColorHit:
    rgba = parse_color_rgba(raw)
    if rgba is not None:
        r, g, b, a = rgba
        norm_hex, lab = f"#{r:02x}{g:02x}{b:02x}", srgb_to_lab(r, g, b)
    else:
        norm_hex, a, lab = "dynamic", None, None
    return ColorHit(
        file=rel, line=line, area=area, context_kind=ctx, raw=raw.strip(), prop=prop,
        selector=selector[:120], theme_branch=branch, norm_hex=norm_hex, alpha=a,
        lab=lab, special_tags=sorted(set(tags)), suggested_group=_suggest_group(rel, prop, selector, rgba, tags),
    )


def _extract_css_colors(rel: str, area: str, ctx: str, prop: str, val: str, base_line: int, selector: str, branch: str) -> list[ColorHit]:
    hits, tags, occupied = [], [], []
    if re.search(r"(linear|radial|conic)-gradient\s*\(", val, re.IGNORECASE):
        tags.append("gradient")
    if "shadow" in prop.lower():
        depth = top_commas = 0
        for ch in val:
            if ch == "(": depth += 1
            elif ch == ")": depth = max(0, depth - 1)
            elif ch == "," and depth == 0: top_commas += 1
        if top_commas >= 1:
            tags.append("multi-shadow")
    if branch not in ("default", "root"):
        tags.append(f"theme-branch:{branch}")

    pos = 0
    while True:
        m = FUNC_HEAD_RE.search(val, pos)
        if not m: break
        expr, end = _extract_balanced_call(val, m.start())
        pos = end
        occupied.append((m.start(), end))
        item_tags = list(tags)
        if re.search(r"var\s*\([^)]*,\s*$", val[: m.start()]): item_tags.append("var-fallback")
        if "var(--" in expr and "-rgb)" in expr: item_tags.append("rgb-triplet-use")
        hits.append(make_hit(rel, base_line + val.count("\n", 0, m.start()), area, ctx, expr, prop, selector, branch, item_tags))

    _in_occ = lambda s, e: any(os_ <= s and e <= oe_ for os_, oe_ in occupied)
    for m in HEX_RE.finditer(val):
        if _in_occ(m.start(), m.end()): continue
        occupied.append((m.start(), m.end()))
        item_tags = list(tags)
        if re.search(r"var\s*\([^)]*,\s*$", val[: m.start()]): item_tags.append("var-fallback")
        hits.append(make_hit(rel, base_line + val.count("\n", 0, m.start()), area, ctx, m.group(0), prop, selector, branch, item_tags))

    if prop.startswith("--") or any(h in prop.lower() for h in COLOR_PROP_HINTS):
        for m in NAMED_RE.finditer(val):
            if _in_occ(m.start(), m.end()): continue
            before = val[m.start() - 1] if m.start() > 0 else " "
            after = val[m.end()] if m.end() < len(val) else " "
            if before in ("-", "_") or after in ("-", "_"): continue
            hits.append(make_hit(rel, base_line + val.count("\n", 0, m.start()), area, ctx, m.group(0), prop, selector, branch, tags))
    return hits


def scan_css_block(rel: str, area: str, css_src: str, start_line: int, rgb_defs: list[dict[str, Any]], rgb_uses: list[dict[str, Any]]) -> list[ColorHit]:
    cleaned = _strip_c_comments(css_src)
    for m in RGB_TRIPLET_DEF_RE.finditer(cleaned):
        rgb_defs.append({"file": rel, "line": start_line + cleaned.count("\n", 0, m.start()), "name": m.group(1), "value": m.group(2).strip()})
    for m in RGB_TRIPLET_USE_RE.finditer(cleaned):
        rgb_uses.append({"file": rel, "line": start_line + cleaned.count("\n", 0, m.start()), "name": m.group(1)})

    hits: list[ColorHit] = []
    stack: list[tuple[str, bool]] = []
    buf: list[str] = []
    buf_start, i, n, in_str = 0, 0, len(cleaned), None

    def _flush(raw_decl: str, decl_offset: int) -> None:
        if ":" not in raw_decl: return
        prop, val = raw_decl.split(":", 1)
        prop_s = prop.strip()
        if not prop_s or prop_s.startswith("@") or "\n" in prop_s: return
        sel = " ".join(s for s, is_at in stack if not is_at and s) or "<top>"
        base = start_line + cleaned.count("\n", 0, decl_offset + raw_decl.index(":") + 1)
        hits.extend(_extract_css_colors(rel, area, "css", prop_s, val, base, sel, _detect_theme_branch(sel)))

    while i < n:
        ch = cleaned[i]
        if in_str:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                i += 1; buf.append(cleaned[i])
            elif ch == in_str:
                in_str = None
        elif ch in ('"', "'"):
            in_str = ch
            if not buf: buf_start = i
            buf.append(ch)
        elif ch == "{":
            head = " ".join("".join(buf).split())
            stack.append((head, head.startswith("@")))
            buf.clear()
        elif ch in (";", "}"):
            if buf: _flush("".join(buf), buf_start); buf.clear()
            if ch == "}" and stack: stack.pop()
        else:
            if not buf and not ch.isspace(): buf_start = i
            if buf or not ch.isspace(): buf.append(ch)
        i += 1
    return hits


def scan_template_or_svg(rel: str, area: str, src: str, start_line: int, ctx: str) -> list[ColorHit]:
    hits: list[ColorHit] = []
    for m in re.finditer(r'(?i)(?<!:)style\s*=\s*"([^"]*)"', src):
        base = start_line + src.count("\n", 0, m.start(1))
        for decl in m.group(1).split(";"):
            if ":" in decl:
                p, v = decl.split(":", 1)
                hits.extend(_extract_css_colors(rel, area, ctx, p.strip(), v, base, "<inline-style>", "default"))
    for m in re.finditer(r'(?i)\b(fill|stroke|stop-color|color|bgcolor)\s*=\s*"([^"]*)"', src):
        prop, val = m.group(1).lower(), m.group(2).strip()
        if val.lower() in ("none", "currentcolor", "transparent", "inherit") or val.startswith("url("): continue
        sub = _extract_css_colors(rel, area, ctx, prop, val, start_line + src.count("\n", 0, m.start(2)), f"<{ctx}-attr>", "default")
        if ctx == "svg" or prop in ("fill", "stroke", "stop-color"):
            for h in sub:
                if "svg-attr" not in h.special_tags: h.special_tags.append("svg-attr")
        hits.extend(sub)
    for m in re.finditer(r':style\s*=\s*"([^"]*)"', src):
        body, base = m.group(1), start_line + src.count("\n", 0, m.start(1))
        for hm in HEX_RE.finditer(body):
            hits.append(make_hit(rel, base + body.count("\n", 0, hm.start()), area, ctx, hm.group(0), ":style", "<vue-bind-style>", "default", ["inline-bind"]))
        pos = 0
        while (fm := FUNC_HEAD_RE.search(body, pos)):
            expr, pos = _extract_balanced_call(body, fm.start())
            hits.append(make_hit(rel, base + body.count("\n", 0, fm.start()), area, ctx, expr, ":style", "<vue-bind-style>", "default", ["inline-bind"]))
    return hits


def scan_script_ts(rel: str, area: str, src: str, start_line: int, rgb_uses: list[dict[str, Any]]) -> list[ColorHit]:
    cleaned = _strip_js_comments(src)
    hits: list[ColorHit] = []
    for pat in (RGB_TRIPLET_USE_RE, re.compile(r"['\"`](--[a-zA-Z0-9_-]+-rgb)['\"`]")):
        for m in pat.finditer(cleaned):
            rgb_uses.append({"file": rel, "line": start_line + cleaned.count("\n", 0, m.start()), "name": m.group(1)})
    str_re = re.compile(r"(\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`)", re.DOTALL)
    for m in str_re.finditer(cleaned):
        lit = m.group(1)[1:-1]
        if not lit or len(lit) > 8000: continue
        base = start_line + cleaned.count("\n", 0, m.start())
        ctx_before = cleaned[max(0, m.start() - 60) : m.start()]
        pm = re.search(r"([A-Za-z_][A-Za-z0-9_-]*)\s*[:=]\s*$", ctx_before)
        prop = pm.group(1) if pm else "script-literal"
        tags = ["script-color"] + (["canvas"] if any(k in ctx_before.lower() for k in ("fillstyle", "strokestyle", "shadowcolor", "canvas", "ctx.")) else [])
        for hm in HEX_RE.finditer(lit):
            if "http://" not in lit and "https://" not in lit:
                hits.append(make_hit(rel, base + lit.count("\n", 0, hm.start()), area, "script_ts", hm.group(0), prop, "<script>", "default", tags))
        pos = 0
        while (fm := FUNC_HEAD_RE.search(lit, pos)):
            expr, pos = _extract_balanced_call(lit, fm.start())
            hits.append(make_hit(rel, base + lit.count("\n", 0, fm.start()), area, "script_ts", expr, prop, "<script>", "default", tags))
    return hits


def scan_json_file(rel: str, area: str, text: str) -> list[ColorHit]:
    hits: list[ColorHit] = []
    for idx, line in enumerate(text.splitlines(), 1):
        km = re.search(r'"([^"]+)"\s*:', line)
        key = km.group(1) if km else "json"
        if "http://" not in line and "https://" not in line:
            for hm in HEX_RE.finditer(line):
                hits.append(make_hit(rel, idx, area, "json", hm.group(0), key, "<manifest/json>", "default", ["plugin-manifest"]))
        pos = 0
        while (fm := FUNC_HEAD_RE.search(line, pos)):
            expr, pos = _extract_balanced_call(line, fm.start())
            hits.append(make_hit(rel, idx, area, "json", expr, key, "<manifest/json>", "default", ["plugin-manifest"]))
    return hits


def scan_csharp_file(rel: str, text: str) -> list[ColorHit]:
    hits: list[ColorHit] = []
    for idx, line in enumerate(_strip_js_comments(text).splitlines(), 1):
        for m in _CS_FROM_ARGB_RE.finditer(line):
            nums = [int(x, 0) for x in re.findall(r"0x[0-9a-fA-F]+|\d+", m.group(2))]
            norm = None
            if len(nums) == 4: norm = f"rgba({nums[1]}, {nums[2]}, {nums[3]}, {round(nums[0] / 255.0, 3)})"
            elif len(nums) == 3: norm = f"rgb({nums[0]}, {nums[1]}, {nums[2]})"
            elif len(nums) == 1 and nums[0] > 255:
                v = nums[0]
                norm = f"rgba({(v >> 16) & 255}, {(v >> 8) & 255}, {v & 255}, {round(((v >> 24) & 255) / 255.0, 3)})"
            hit = make_hit(rel, idx, "host_cs", "csharp", norm or m.group(0), m.group(1), line.strip()[:100], "default", ["host-native"])
            hit.raw = m.group(0)
            hits.append(hit)
        for m in _CS_NAMED_COLOR_RE.finditer(line):
            if m.group(1) in _CS_EXEMPT_NAMED: continue
            low = m.group(1).lower()
            hit = make_hit(rel, idx, "host_cs", "csharp", low if low in NAMED_COLORS else m.group(0), "Color", line.strip()[:100], "default", ["host-native"])
            hit.raw = m.group(0)
            hits.append(hit)
        if _CS_COLOR_CTX_RE.search(line) and "0x" in line.lower():
            if not any(tok in line for tok in ("WM_", "WS_", "SWP_", "DWMWA_", "GWL_", "CS_")):
                for m in _CS_HEX_UINT_RE.finditer(line):
                    if len(m.group(1)) in (6, 8):
                        hits.append(make_hit(rel, idx, "host_cs", "csharp", m.group(0), "uint-color", line.strip()[:100], "default", ["host-native", "dwm-uint"]))
        for sm in re.finditer(r'"([^"]*)"', line):
            s = sm.group(1)
            for hm in HEX_RE.finditer(s):
                hits.append(make_hit(rel, idx, "host_cs", "csharp", hm.group(0), "cs-string", line.strip()[:100], "default", ["host-native"]))
            pos = 0
            while (fm := FUNC_HEAD_RE.search(s, pos)):
                expr, pos = _extract_balanced_call(s, fm.start())
                hits.append(make_hit(rel, idx, "host_cs", "csharp", expr, "cs-string", line.strip()[:100], "default", ["host-native"]))
    return hits


def scan_python_plugin(rel: str, text: str) -> list[ColorHit]:
    hits: list[ColorHit] = []
    for idx, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith("#") or "http://" in line or "https://" in line or "re.compile" in line:
            continue
        for sm in re.finditer(r"(['\"])((?:\\.|(?!\1).){2,120})\1", line):
            val = sm.group(2)
            if re.fullmatch(r"#[0-9a-fA-F]{6}|#[0-9a-fA-F]{8}|#[0-9a-fA-F]{3}", val):
                hits.append(make_hit(rel, idx, "plugins", "python", val, "py-literal", stripped[:100], "default", ["plugin-python"]))
            elif (fm := FUNC_HEAD_RE.search(val)):
                expr, _ = _extract_balanced_call(val, fm.start())
                hits.append(make_hit(rel, idx, "plugins", "python", expr, "py-literal", stripped[:100], "default", ["plugin-python"]))
    return hits
