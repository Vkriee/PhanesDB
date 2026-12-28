"""基于 host/phanesdb.svg 生成高清多尺寸 Windows 应用图标 (host/phanesdb.ico)。"""

from __future__ import annotations

import io
import os
from PIL import Image, ImageDraw

ICO_SIZES: list[tuple[int, int]] = [
    (16, 16),
    (24, 24),
    (32, 32),
    (48, 48),
    (64, 64),
    (128, 128),
    (256, 256),
]


def _quad_bezier_points(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    steps: int = 48,
) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for i in range(steps):
        t = i / float(steps)
        mt = 1.0 - t
        x = mt * mt * p0[0] + 2.0 * mt * t * p1[0] + t * t * p2[0]
        y = mt * mt * p0[1] + 2.0 * mt * t * p1[1] + t * t * p2[1]
        pts.append((x, y))
    return pts


def _render_phanesdb_svg_pillow(canvas_size: int = 2048) -> Image.Image:
    """以 4x 超采样精确光栅化 host/phanesdb.svg（零原生 Cairo DLL 依赖）。"""
    s = canvas_size / 512.0
    img = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # 1. 深色圆角底板 <rect x="16" y="16" width="480" height="480" rx="112" fill="#1f1f1f" stroke="#2f2f2f" stroke-width="4"/>
    draw.rounded_rectangle(
        (16 * s, 16 * s, 496 * s, 496 * s),
        radius=112 * s,
        fill=(0x1F, 0x1F, 0x1F, 255),
        outline=(0x2F, 0x2F, 0x2F, 255),
        width=max(1, int(round(4 * s))),
    )

    # 2. 内轨道圆环 <circle cx="256" cy="256" r="150" fill="none" stroke="#555555" stroke-width="12"/>
    draw.ellipse(
        ((256 - 150) * s, (256 - 150) * s, (256 + 150) * s, (256 + 150) * s),
        outline=(0x55, 0x55, 0x55, 255),
        width=max(1, int(round(12 * s))),
    )

    # 3. 倾斜椭圆轨道与卫星 <g transform="rotate(-28 256 256)">
    orbit = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(orbit)
    odraw.ellipse(
        ((256 - 196) * s, (256 - 64) * s, (256 + 196) * s, (256 + 64) * s),
        outline=(0xBD, 0xBD, 0xBD, 255),
        width=max(1, int(round(14 * s))),
    )
    odraw.ellipse(
        ((452 - 18) * s, (256 - 18) * s, (452 + 18) * s, (256 + 18) * s),
        fill=(0x1F, 0x1F, 0x1F, 255),
        outline=(0xE8, 0xE8, 0xE8, 255),
        width=max(1, int(round(10 * s))),
    )
    # SVG rotate(-28) 为逆时针 28°，与 Pillow Image.rotate(+28) 方向一致
    orbit_rot = orbit.rotate(28.0, resample=Image.Resampling.BICUBIC, center=(256 * s, 256 * s))
    img = Image.alpha_composite(img, orbit_rot)
    draw = ImageDraw.Draw(img)

    # 4. 左下卫星 <circle cx="181" cy="386" r="18" fill="#1f1f1f" stroke="#e8e8e8" stroke-width="10"/>
    draw.ellipse(
        ((181 - 18) * s, (386 - 18) * s, (181 + 18) * s, (386 + 18) * s),
        fill=(0x1F, 0x1F, 0x1F, 255),
        outline=(0xE8, 0xE8, 0xE8, 255),
        width=max(1, int(round(10 * s))),
    )

    # 5. 中央四角星芒 <path d="M256 186 Q267 245 326 256 Q267 267 256 326 Q245 267 186 256 Q245 245 256 186Z" fill="#e8e8e8"/>
    star_pts: list[tuple[float, float]] = []
    star_pts.extend(_quad_bezier_points((256 * s, 186 * s), (267 * s, 245 * s), (326 * s, 256 * s)))
    star_pts.extend(_quad_bezier_points((326 * s, 256 * s), (267 * s, 267 * s), (256 * s, 326 * s)))
    star_pts.extend(_quad_bezier_points((256 * s, 326 * s), (245 * s, 267 * s), (186 * s, 256 * s)))
    star_pts.extend(_quad_bezier_points((186 * s, 256 * s), (245 * s, 245 * s), (256 * s, 186 * s)))
    draw.polygon(star_pts, fill=(0xE8, 0xE8, 0xE8, 255))

    return img


def _render_svg_highres(svg_path: str, canvas_size: int = 2048) -> Image.Image:
    if svg_path and os.path.isfile(svg_path):
        try:
            import cairosvg  # type: ignore

            png_bytes = cairosvg.svg2png(
                url=svg_path,
                output_width=canvas_size,
                output_height=canvas_size,
            )
            with Image.open(io.BytesIO(png_bytes)) as im:
                return im.convert("RGBA")
        except Exception:
            pass
    return _render_phanesdb_svg_pillow(canvas_size=canvas_size)


def generate_app_ico(ico_path: str, svg_path: str | None = None) -> str:
    abs_ico = os.path.abspath(ico_path)
    os.makedirs(os.path.dirname(abs_ico), exist_ok=True)
    if svg_path is None:
        svg_path = os.path.join(os.path.dirname(abs_ico), "phanesdb.svg")
    master = _render_svg_highres(svg_path, canvas_size=2048)
    base_256 = master.resize((256, 256), Image.Resampling.LANCZOS)
    tmp_path = f"{abs_ico}.tmp"
    try:
        base_256.save(tmp_path, format="ICO", sizes=ICO_SIZES)
        os.replace(tmp_path, abs_ico)
    except Exception:
        try:
            if os.path.isfile(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise
    return abs_ico


if __name__ == "__main__":
    base_dir = os.path.dirname(os.path.abspath(__file__))
    out = os.path.join(base_dir, "phanesdb.ico")
    svg = os.path.join(base_dir, "phanesdb.svg")
    generate_app_ico(out, svg_path=svg)
    print("Generated:", out)
