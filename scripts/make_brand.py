"""Generate the original brand images (no third party marks).

Run: .venv/bin/python scripts/make_brand.py
Writes custom_components/unifi_matter_sync/brand/{icon,icon@2x,logo,logo@2x}.png
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).parents[1] / "custom_components" / "unifi_matter_sync" / "brand"
BG = (30, 94, 168, 255)
FG = (255, 255, 255, 255)
ACCENT = (120, 200, 255, 255)


def draw(size: int) -> Image.Image:
    """Draw two linked mesh nodes and a check mark on a rounded square."""
    scale = 4
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, s - 1, s - 1), radius=s // 5, fill=BG)
    nodes = [(0.28, 0.32), (0.72, 0.32), (0.50, 0.70)]
    pts = [(int(x * s), int(y * s)) for x, y in nodes]
    width = s // 28
    for a in range(3):
        for b in range(a + 1, 3):
            d.line([pts[a], pts[b]], fill=ACCENT, width=width)
    r = s // 11
    for x, y in pts:
        d.ellipse((x - r, y - r, x + r, y + r), fill=FG)
    cx, cy = pts[2]
    d.line(
        [(cx - r // 2, cy), (cx - r // 8, cy + r // 2), (cx + r // 2, cy - r // 3)],
        fill=BG,
        width=width,
        joint="curve",
    )
    return img.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    """Write all brand images."""
    OUT.mkdir(parents=True, exist_ok=True)
    draw(256).save(OUT / "icon.png", optimize=True)
    draw(512).save(OUT / "icon@2x.png", optimize=True)
    draw(256).save(OUT / "logo.png", optimize=True)
    draw(512).save(OUT / "logo@2x.png", optimize=True)


if __name__ == "__main__":
    main()
