"""PhanesDB 全局写死颜色静态审计与 CIELAB 聚类脚本 (tools/color_audit.py)。

阶段 0 只读调研工具：扫描 ui/src、ui/index.html、plugins/*、host/*.cs，
提取全部字面量色值、--*-rgb 三元组、主题分支覆写、渐变/多重阴影、
脚本/SVG/Canvas 字符串色、插件色与 C# 宿主原生色，按 CIELAB ΔE<2 聚类，
并原子输出 docs/generated/color_audit.{json,md}。

用法：
  python tools/color_audit.py
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict
import json
import math
import os
from pathlib import Path
import sys
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if __package__:
    from .color_audit_parsers import (
        ColorHit, SCRIPT_BLOCK_RE, STYLE_BLOCK_RE, TEMPLATE_BLOCK_RE, line_of,
        scan_csharp_file, scan_css_block, scan_json_file, scan_python_plugin,
        scan_script_ts, scan_template_or_svg,
    )
else:
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    from tools.color_audit_parsers import (
        ColorHit, SCRIPT_BLOCK_RE, STYLE_BLOCK_RE, TEMPLATE_BLOCK_RE, line_of,
        scan_csharp_file, scan_css_block, scan_json_file, scan_python_plugin,
        scan_script_ts, scan_template_or_svg,
    )

EXCLUDED_DIRS = frozenset({"__pycache__", "node_modules", "dist", "data", ".git", ".venv"})
EXCLUDED_EXTS = frozenset({".db", ".sqlite", ".exe", ".ico", ".riv", ".png", ".jpg", ".webp", ".woff2"})


def _iter_scan_files(root: Path) -> list[tuple[Path, str]]:
    targets: list[tuple[Path, str]] = []
    ui_index = root / "ui" / "index.html"
    if ui_index.is_file():
        targets.append((ui_index, "ui_html"))
    for base_rel, area, exts in (
        ("ui/src", "ui_src", {".vue", ".css", ".ts", ".tsx", ".js", ".jsx", ".html", ".svg"}),
        ("plugins", "plugins", {".vue", ".css", ".ts", ".tsx", ".js", ".jsx", ".html", ".svg", ".json", ".py"}),
        ("host", "host_cs", {".cs", ".svg"}),
    ):
        base = root / base_rel
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS and not d.startswith("."))
            for fn in sorted(filenames):
                if fn.startswith("."):
                    continue
                fp = Path(dirpath) / fn
                ext = fp.suffix.lower()
                if ext in EXCLUDED_EXTS or ext not in exts:
                    continue
                rel = fp.relative_to(root).as_posix()
                eff_area = "tokens_css" if rel == "ui/src/styles/tokens.css" else ("host_icon_svg" if area == "host_cs" and ext == ".svg" else area)
                targets.append((fp, eff_area))
    return targets


def _cluster_colors(hits: list[ColorHit], delta_e_threshold: float = 2.0) -> list[dict[str, Any]]:
    clusters: list[dict[str, Any]] = []
    for h in hits:
        if h.lab is None:
            continue
        l1, a1, b1 = h.lab
        matched = next(
            (c for c in clusters if math.sqrt((l1 - c["rep_lab"][0]) ** 2 + (a1 - c["rep_lab"][1]) ** 2 + (b1 - c["rep_lab"][2]) ** 2) < delta_e_threshold),
            None,
        )
        loc = f"{h.file}:{h.line}"
        if matched is None:
            clusters.append({
                "rep_hex": h.norm_hex, "rep_lab": h.lab, "count": 1,
                "alphas": Counter({str(h.alpha): 1}), "groups": Counter({h.suggested_group: 1}),
                "areas": Counter({h.area: 1}), "raw_samples": Counter({h.raw: 1}), "examples": [loc],
            })
        else:
            matched["count"] += 1
            matched["alphas"][str(h.alpha)] += 1
            matched["groups"][h.suggested_group] += 1
            matched["areas"][h.area] += 1
            matched["raw_samples"][h.raw] += 1
            if len(matched["examples"]) < 5 and loc not in matched["examples"]:
                matched["examples"].append(loc)
    clusters.sort(key=lambda c: (-c["count"], c["rep_hex"]))
    for c in clusters:
        c["alphas"] = dict(c["alphas"].most_common(8))
        c["groups"] = dict(c["groups"].most_common(5))
        c["areas"] = dict(c["areas"].most_common(5))
        c["raw_samples"] = dict(c["raw_samples"].most_common(6))
    return clusters


def run_audit(root: Path) -> dict[str, Any]:
    all_hits: list[ColorHit] = []
    rgb_defs: list[dict[str, Any]] = []
    rgb_uses: list[dict[str, Any]] = []
    scanned_files: list[str] = []

    for fp, area in _iter_scan_files(root):
        rel = fp.relative_to(root).as_posix()
        scanned_files.append(rel)
        try:
            text = fp.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        ext = fp.suffix.lower()
        if ext == ".css":
            all_hits.extend(scan_css_block(rel, area, text, 1, rgb_defs, rgb_uses))
        elif ext == ".vue":
            for m in STYLE_BLOCK_RE.finditer(text):
                all_hits.extend(scan_css_block(rel, area, m.group(1), line_of(text, m.start(1)), rgb_defs, rgb_uses))
            for m in TEMPLATE_BLOCK_RE.finditer(text):
                all_hits.extend(scan_template_or_svg(rel, area, m.group(1), line_of(text, m.start(1)), "vue_template"))
            for m in SCRIPT_BLOCK_RE.finditer(text):
                all_hits.extend(scan_script_ts(rel, area, m.group(1), line_of(text, m.start(1)), rgb_uses))
        elif ext in (".ts", ".tsx", ".js", ".jsx"):
            all_hits.extend(scan_script_ts(rel, area, text, 1, rgb_uses))
        elif ext in (".html", ".svg"):
            ctx = "svg" if ext == ".svg" else "vue_template"
            for m in STYLE_BLOCK_RE.finditer(text):
                all_hits.extend(scan_css_block(rel, area, m.group(1), line_of(text, m.start(1)), rgb_defs, rgb_uses))
            all_hits.extend(scan_template_or_svg(rel, area, text, 1, ctx))
        elif ext == ".json":
            all_hits.extend(scan_json_file(rel, area, text))
        elif ext == ".cs":
            all_hits.extend(scan_csharp_file(rel, text))
        elif ext == ".py":
            all_hits.extend(scan_python_plugin(rel, text))

    return {
        "scanned_file_count": len(scanned_files),
        "total_hits": len(all_hits),
        "summary": {
            "by_area": dict(Counter(h.area for h in all_hits).most_common()),
            "by_group": dict(Counter(h.suggested_group for h in all_hits).most_common()),
            "by_theme_branch": dict(Counter(h.theme_branch for h in all_hits).most_common()),
            "by_context": dict(Counter(h.context_kind for h in all_hits).most_common()),
            "special_tags": dict(Counter(t for h in all_hits for t in h.special_tags).most_common()),
        },
        "rgb_triplets": {
            "def_count": len(rgb_defs),
            "use_count": len(rgb_uses),
            "defs": rgb_defs,
            "uses_by_name": dict(Counter(u["name"] for u in rgb_uses).most_common()),
            "uses_by_file": dict(Counter(u["file"] for u in rgb_uses).most_common()),
            "uses": rgb_uses,
        },
        "top_files": [{"file": f, "count": c} for f, c in Counter(h.file for h in all_hits).most_common()],
        "clusters": _cluster_colors(all_hits, delta_e_threshold=2.0),
        "hits": [asdict(h) for h in all_hits],
    }


def _render_markdown(report: dict[str, Any]) -> str:
    s, rgb = report["summary"], report["rgb_triplets"]
    lines = [
        "# Color Audit Report (Stage 0)",
        "",
        "> Auto-generated by `python tools/color_audit.py`. Read-only audit for `docs/plans/theme-tokens.md`.",
        "",
        f"- Scanned files: **{report['scanned_file_count']}** | Total color hits: **{report['total_hits']}** | CIELAB (ΔE<2) clusters: **{len(report['clusters'])}**",
        f"- `--*-rgb` triplet defs: **{rgb['def_count']}** | uses: **{rgb['use_count']}**",
        "",
        "## 1. Summary by Area / Group / Theme Branch",
        "",
        "| Dimension | Breakdown |",
        "| :--- | :--- |",
        f"| Area | {', '.join(f'`{k}`: {v}' for k, v in s['by_area'].items())} |",
        f"| Group | {', '.join(f'`{k}`: {v}' for k, v in s['by_group'].items())} |",
        f"| Theme Branch | {', '.join(f'`{k}`: {v}' for k, v in s['by_theme_branch'].items())} |",
        f"| Context | {', '.join(f'`{k}`: {v}' for k, v in s['by_context'].items())} |",
        f"| Special Tags | {', '.join(f'`{k}`: {v}' for k, v in s['special_tags'].items())} |",
        "",
        "## 2. `--*-rgb` Triplet Usage (Assumption A2)",
        "",
        f"- Definitions ({rgb['def_count']}): " + ", ".join(f"`{d['name']}` ({d['file']}:{d['line']})" for d in rgb["defs"]),
        f"- Uses by token ({rgb['use_count']}): " + ", ".join(f"`{k}`×{v}" for k, v in rgb["uses_by_name"].items()),
        "- Uses by file: " + ", ".join(f"`{k}`×{v}" for k, v in rgb["uses_by_file"].items()),
        "",
        "## 3. File Hotspots",
        "",
        "| File | Hits |",
        "| :--- | :---: |",
    ] + [f"| `{item['file']}` | {item['count']} |" for item in report["top_files"]] + [
        "",
        "## 4. Top CIELAB Color Clusters (ΔE < 2.0)",
        "",
        "| # | Rep Hex | Lab (L, a, b) | Hits | Primary Group | Alphas | Raw Samples | Examples |",
        "| :-: | :--- | :--- | :---: | :--- | :--- | :--- | :--- |",
    ]
    for idx, c in enumerate(report["clusters"][:80], 1):
        top_group = next(iter(c["groups"]), "-")
        alphas = ", ".join(f"{k}×{v}" for k, v in list(c["alphas"].items())[:4])
        samples = ", ".join(f"`{k}`" for k in list(c["raw_samples"].keys())[:3])
        ex = ", ".join(f"`{e}`" for e in c["examples"][:3])
        lines.append(f"| {idx} | `{c['rep_hex']}` | `{c['rep_lab']}` | {c['count']} | `{top_group}` | {alphas} | {samples} | {ex} |")

    lines.extend([
        "",
        "## 5. Detailed Hits",
        "",
        "| File:Line | Raw | Property | Selector | Branch | Norm (Hex / Lab / α) | Group | Tags |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ])
    for h in report["hits"]:
        raw_esc = h["raw"].replace("|", "\\|").replace("\n", " ")
        sel_esc = h["selector"].replace("|", "\\|").replace("\n", " ")[:60]
        norm = f"`{h['norm_hex']}`" + (f" `{tuple(h['lab'])}`" if h["lab"] else "") + (f" α={h['alpha']}" if h["alpha"] is not None and h["alpha"] != 1.0 else "")
        lines.append(f"| `{h['file']}:{h['line']}` | `{raw_esc}` | `{h['prop']}` | `{sel_esc}` | `{h['theme_branch']}` | {norm} | `{h['suggested_group']}` | {','.join(h['special_tags'])} |")
    return "\n".join(lines) + "\n"


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def main() -> int:
    parser = argparse.ArgumentParser(description="PhanesDB 全局写死颜色静态审计与 CIELAB 聚类脚本")
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT, help="仓库根目录")
    args = parser.parse_args()
    root = args.root.resolve()
    report = run_audit(root)
    out_dir = root / "docs" / "generated"
    _atomic_write(out_dir / "color_audit.json", json.dumps(report, ensure_ascii=False, indent=2))
    _atomic_write(out_dir / "color_audit.md", _render_markdown(report))
    print(f"[color_audit] scanned={report['scanned_file_count']} hits={report['total_hits']} clusters={len(report['clusters'])} rgb_defs={report['rgb_triplets']['def_count']} rgb_uses={report['rgb_triplets']['use_count']}")
    for k, v in report["summary"]["by_area"].items():
        print(f"  area[{k}]: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
