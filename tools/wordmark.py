"""Render the README wordmark pair from the header's own brand treatment.

The pair is the `.brand` rule in `src/health_mcp/ui.py` as the page draws it: the word in
`--text` with `mcp` in `--brand`, on a transparent background, cropped to the glyphs. The
README shows the result at 260 pixels wide, and the type is set twice that size so the
browser downscales instead of upscaling.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

BASE = 192  # halved below, for 96 pixels of type in the saved file
TRACKING = -0.01 * BASE  # .brand letter-spacing: -0.01em
FIRST, SECOND = "health", "mcp"
THEMES = {"light": ("#161b22", "#a8560c"), "dark": ("#e6eaf0", "#f9a03f")}
FACES = (
    "C:/Windows/Fonts/segoeuib.ttf",  # what system-ui resolves to on Windows
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)


def face() -> ImageFont.FreeTypeFont:
    for path in FACES:
        if Path(path).exists():
            return ImageFont.truetype(path, BASE)
    raise SystemExit(f"no bold face found; add one of {', '.join(FACES)} to FACES")


def render(font: ImageFont.FreeTypeFont, ink: str, brand: str, out: Path) -> None:
    canvas = Image.new("RGBA", (BASE * 8, BASE * 3), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    x = BASE
    for text, colour in ((FIRST, ink), (SECOND, brand)):
        for char in text:
            draw.text((x, BASE * 2), char, font=font, fill=colour, anchor="ls")
            x += font.getlength(char) + TRACKING
    cropped = canvas.crop(canvas.getbbox())
    size = (round(cropped.width / 2), round(cropped.height / 2))
    cropped.resize(size, Image.LANCZOS).save(out, optimize=True)
    print(f"{out} {size[0]}x{size[1]}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="docs/images")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    font = face()
    for theme, (ink, brand) in THEMES.items():
        render(font, ink, brand, out / f"wordmark-on-{theme}.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
