# GClaude Indexer: document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Generates the social preview image of the repository.

Run it with the project's venv, from the repository root:

    .\\venv\\Scripts\\python.exe docs\\social-preview.py

The images are 1280x640, the format GitHub asks for in Settings > General >
Social preview, written to `docs/media/`. The colours are those of the dark
Studio theme and the fonts are the ones shipped with the program (Inter and
JetBrains Mono), so the image follows the interface. The screenshot of the
Run screen (`docs/media/run-*.png`) goes on the right: retake the
screenshots first, when the look changes.

The image has to work large in a browser tab and tiny in a link card:
heavy title, well spaced badges and nothing that can only be read in the
large version.
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent
MEDIA = ROOT / "docs" / "media"
FONTS = ROOT / "gclaude_indexer" / "web" / "static" / "fonts"
VERSION = "0.1"

WIDTH, HEIGHT = 1280, 640

# Dark Studio theme (style.css).
BACKGROUND = (20, 20, 19)
SURFACE = (34, 34, 32)
BORDER = (47, 47, 43)
TEXT = (236, 235, 230)
TEXT_MUTED = (163, 162, 154)
ACCENT = (45, 212, 191)
ACCENT_MUTED = (19, 58, 53)

TEXT_X = 72
PROJECT_ADDRESS = "github.com/alexccastilho/gclaude-indexer"


def _font(file_name: str, size: int, weight: int) -> ImageFont.FreeTypeFont:
    font = ImageFont.truetype(str(FONTS / file_name), size)
    font.set_variation_by_axes([weight])
    return font


def _inter(size: int, weight: int) -> ImageFont.FreeTypeFont:
    return _font("inter-latin-wght-normal.woff2", size, weight)


def _mono(size: int, weight: int) -> ImageFont.FreeTypeFont:
    return _font("jetbrains-mono-latin-wght-normal.woff2", size, weight)


def _rounded(image: Image.Image, radius: int) -> Image.Image:
    mask = Image.new("L", image.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, *image.size], radius, fill=255)
    image.putalpha(mask)
    return image


def compose(lines: tuple[str, str], screenshot: str, output: str) -> Path:
    image = Image.new("RGB", (WIDTH, HEIGHT), BACKGROUND)

    # A faint turquoise glow behind the screenshot gives depth without
    # competing with the text.
    glow = Image.new("RGB", (WIDTH, HEIGHT), BACKGROUND)
    ImageDraw.Draw(glow).ellipse([700, 40, 1400, 700], fill=ACCENT_MUTED)
    image = Image.blend(image, glow.filter(ImageFilter.GaussianBlur(140)), 0.9)

    # The screenshot of the interface, in a window that runs off the right edge.
    screen = Image.open(MEDIA / screenshot).convert("RGB")
    screen_width = 780
    screen = screen.resize((screen_width, round(screen.height * screen_width / screen.width)), Image.LANCZOS)
    screen_x, screen_y = 640, 118
    shadow = Image.new("L", (WIDTH, HEIGHT), 0)
    ImageDraw.Draw(shadow).rounded_rectangle(
        [screen_x, screen_y + 18, screen_x + screen.width, screen_y + screen.height + 18], 16, fill=170
    )
    image.paste((0, 0, 0), (0, 0), shadow.filter(ImageFilter.GaussianBlur(26)))
    frame = Image.new("RGB", (screen.width + 2, screen.height + 2), BORDER)
    image.paste(_rounded(frame, 15), (screen_x - 1, screen_y - 1), frame)
    screen = _rounded(screen.convert("RGB"), 14)
    image.paste(screen, (screen_x, screen_y), screen)

    draw = ImageDraw.Draw(image)

    logo = Image.open(ROOT / "logo.png").convert("RGBA").resize((76, 76), Image.LANCZOS)
    image.paste(logo, (TEXT_X, 150), logo)

    draw.text((TEXT_X, 252), "GClaude", font=_inter(70, 760), fill=TEXT)
    draw.text((TEXT_X, 328), "Indexer", font=_inter(70, 760), fill=TEXT)
    body = _inter(25, 420)
    draw.text((TEXT_X, 428), lines[0], font=body, fill=TEXT_MUTED)
    draw.text((TEXT_X, 462), lines[1], font=body, fill=TEXT_MUTED)

    # Badges in the mono font, each in a discreet pill.
    badge = _mono(16, 600)
    x = TEXT_X
    for text in ("WINDOWS", "LOCAL", "MIT", VERSION):
        width = draw.textlength(text, font=badge) + 22
        draw.rounded_rectangle([x, 520, x + width, 550], 7, fill=SURFACE, outline=BORDER)
        draw.text((x + 11, 525), text, font=badge, fill=ACCENT)
        x += width + 10

    address = _inter(16, 450)
    draw.text((TEXT_X, 588), PROJECT_ADDRESS, font=address, fill=TEXT_MUTED)

    # Thin strip at the top, in the accent colour.
    draw.rectangle([0, 0, WIDTH, 4], fill=ACCENT)

    destination = MEDIA / output
    image.save(destination, format="PNG", optimize=True)
    return destination


def main() -> int:
    generated = [
        compose(("A folder of documents becomes an index", "Claude can read, locally on your PC."),
               "run-en.png", "social-preview.png"),
        compose(("Uma pasta de documentos vira um índice", "que o Claude lê, sem sair do seu PC."),
               "run-pt.png", "social-preview-pt-BR.png"),
    ]
    for path in generated:
        # GitHub refuses anything above 1 MB.
        print(f"{path.name}: {path.stat().st_size / 1024:.0f} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
