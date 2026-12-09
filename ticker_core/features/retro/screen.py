"""Own the phosphor palette, sprites, and screen effects of the retro terminal style.

Text uses green phosphor tones. Amber marks warnings and alerts.
Team logos, covers, and weather icons become blocky sprites in the 64 color EGA palette.
Every finished surface gets scanlines: each odd pixel row is dimmer than each even row.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from PIL import Image, ImageChops, ImageDraw

from ticker_core.features.sports.logo_rendering import get_prepared_team_logo

from .glyphs import CELL_W, GLYPH_H, draw_text, fit_text, text_width

PANEL_W = 384
PANEL_H = 32
CARD_W = 96
ROW_H = 8

PHOSPHOR = (70, 255, 110)
MID = (30, 165, 64)
DIM = (12, 72, 28)
AMBER = (255, 176, 0)
BLACK = (0, 0, 0)
RED_CARD = (255, 40, 40)
# Each odd row keeps this share of its light, in 1/255 steps.
SCANLINE = 140
EGA_LEVELS = (0, 85, 170, 255)
_EGA_GREY = (85, 85, 85)

Color = tuple[int, int, int]


class LogoSource(Protocol):
    """Return prepared logos without I/O."""

    def get(self, url: str | None, size: tuple[int, int], *args: Any) -> Image.Image | None:
        """Return one prepared RGBA logo."""


def blink(seconds: float) -> bool:
    """Return the cursor phase of a terminal that blinks twice each second."""
    return int(seconds * 2) % 2 == 0


def canvas(width: int = PANEL_W) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    """Return one black screen surface and its draw object."""
    image = Image.new("RGB", (width, PANEL_H), BLACK)
    return image, ImageDraw.Draw(image)


def scanlines(image: Image.Image) -> Image.Image:
    """Dim every odd pixel row to show the CRT scanline structure."""
    rgb = image.convert("RGB")
    mask = Image.new("L", rgb.size, 255)
    mask_draw = ImageDraw.Draw(mask)
    for y in range(1, rgb.height, 2):
        mask_draw.line((0, y, rgb.width - 1, y), fill=SCANLINE)
    return ImageChops.multiply(rgb, Image.merge("RGB", (mask, mask, mask)))


def text(draw: ImageDraw.ImageDraw, x: int, y: int, value: object, fill: Color, *, width: int | None = None,
         scale: int = 1) -> int:
    """Draw one cell text run, shortened to a width when given, and return its end."""
    run = fit_text(value, width, scale) if width is not None else value
    return draw_text(draw, x, y, run, fill, scale=scale)


def right_text(draw: ImageDraw.ImageDraw, right: int, y: int, value: object, fill: Color, *, scale: int = 1) -> int:
    """Draw one cell text run that ends at the right edge and return its left edge."""
    left = right - text_width(value, scale) + 1
    draw_text(draw, left, y, value, fill, scale=scale)
    return left


def center_text(draw: ImageDraw.ImageDraw, left: int, width: int, y: int, value: object, fill: Color, *,
                scale: int = 1) -> int:
    """Draw one cell text run centered in a span and return its end."""
    run = fit_text(value, width, scale)
    return draw_text(draw, left + (width - text_width(run, scale)) // 2, y, run, fill, scale=scale)


def inverse_bar(draw: ImageDraw.ImageDraw, left: int, right: int, top: int, fill: Color) -> None:
    """Draw one inverse video row that holds black text."""
    draw.rectangle((left, top, right, top + ROW_H - 1), fill=fill)


def cursor(draw: ImageDraw.ImageDraw, x: int, y: int, seconds: float, fill: Color = PHOSPHOR) -> None:
    """Draw the blinking block cursor in one character cell."""
    if blink(seconds):
        draw.rectangle((x, y, x + CELL_W - 2, y + GLYPH_H - 1), fill=fill)


def meter(draw: ImageDraw.ImageDraw, x: int, y: int, cells: int, ratio: float, fill: Color = PHOSPHOR) -> int:
    """Draw a bracketed block progress meter and return its end."""
    filled = round(max(0.0, min(1.0, ratio)) * cells)
    x = draw_text(draw, x, y, "[", MID)
    x = draw_text(draw, x, y, "█" * filled, fill)
    x = draw_text(draw, x, y, "░" * (cells - filled), DIM)
    return draw_text(draw, x, y, "]", MID)


def ega(color: tuple[int, ...]) -> Color:
    """Return the nearest color of the 64 color EGA palette."""
    return tuple(min(EGA_LEVELS, key=lambda level: abs(level - channel)) for channel in color[:3])  # type: ignore[return-value]


def sprite(image: Image.Image | None, cells: int, scale: int = 2) -> Image.Image | None:
    """Reduce one prepared image to a blocky EGA sprite of cells x cells pixels at a scale."""
    if image is None:
        return None
    small = image.convert("RGBA").resize((cells, cells), Image.Resampling.BOX)
    pixels = small.load()
    assert pixels is not None
    for y in range(cells):
        for x in range(cells):
            red, green, blue, alpha = pixels[x, y]
            if alpha < 110:
                pixels[x, y] = (0, 0, 0, 0)
                continue
            color = ega((red, green, blue))
            # Black logo pixels become dark grey so that they show on the black screen.
            pixels[x, y] = (*(color if color != BLACK else _EGA_GREY), 255)
    return small.resize((cells * scale, cells * scale), Image.Resampling.NEAREST)


def paste_sprite(canvas_image: Image.Image, image: Image.Image | None, xy: tuple[int, int]) -> bool:
    """Paste one sprite with its binary alpha mask."""
    if image is None:
        return False
    canvas_image.paste(image, xy, image)
    return True


def team_sprite(logos: LogoSource, item: Mapping[str, Any], prefix: str, cells: int = 12,
                scale: int = 2) -> Image.Image | None:
    """Return the blocky sprite of one team logo from the prepared 24 pixel asset."""
    url = str(item.get(f"{prefix}_logo") or "") or None
    logo = get_prepared_team_logo(logos, url, (24, 24), item.get(f"{prefix}_logo_rendering"))
    return sprite(logo, cells, scale)


def placeholder(draw: ImageDraw.ImageDraw, x: int, y: int, size: int, label: object) -> None:
    """Draw a framed box with a short label when a sprite is missing."""
    draw.rectangle((x, y, x + size - 1, y + size - 1), outline=DIM)
    center_text(draw, x, size, y + (size - GLYPH_H) // 2, str(label or "?")[: max(1, size // CELL_W)], MID)
