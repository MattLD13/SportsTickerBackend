"""Own the fonts, colors, and pixel primitives of the original ticker style.

The first controller drew 64 pixel game cards on a 128x32 panel with DejaVu Sans.
This module keeps those font sizes and colors so every throwback scene shares them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from ticker_core.rendering.fonts import load_display_font

CARD_W = 64
PANEL_W = 384
PANEL_H = 32

WHITE = (255, 255, 255)
STATUS_GREY = (180, 180, 180)
ABBR_GREY = (150, 150, 150)
CLOCK_BLUE = (0, 41, 91)
AMPM_GREY = (100, 100, 100)
EMPTY_GREY = (50, 50, 50)
DIM_BASE = (60, 60, 60)
YELLOW = (255, 255, 0)
DOWN_GREEN = (0, 255, 0)
RED_ZONE = (255, 0, 0)
BALL_BROWN = (170, 85, 0)
HIGH_RED = (255, 100, 100)
LOW_BLUE = (100, 100, 255)
SUN = (255, 220, 0)
CLOUD = (200, 200, 200)
RAIN_CLOUD = (100, 100, 100)
RAIN = (0, 0, 255)
GAIN = (0, 255, 0)
LOSS = (255, 0, 0)

Font = ImageFont.FreeTypeFont


@dataclass(frozen=True, slots=True)
class ThrowbackFonts:
    """Provide the five font sizes of the original controller."""

    font: Font
    tiny: Font
    micro: Font
    big: Font
    clock: Font


@lru_cache(maxsize=1)
def load_throwback_fonts() -> ThrowbackFonts:
    """Load the original DejaVu Sans sizes from the bundled font files."""
    return ThrowbackFonts(
        font=load_display_font(10, bold=True),
        tiny=load_display_font(9),
        micro=load_display_font(7),
        big=load_display_font(16, bold=True),
        clock=load_display_font(14, bold=True),
    )


def text_width(draw: ImageDraw.ImageDraw, text: str, font: Font) -> float:
    """Return the advance width of one text run."""
    return draw.textlength(text, font=font)


def fit(draw: ImageDraw.ImageDraw, text: object, font: Font, width: float) -> str:
    """Shorten one text run from the right until it fits the width."""
    value = str(text or "")
    while value and text_width(draw, value, font) > width:
        value = value[:-1]
    return value.rstrip()


def centered(draw: ImageDraw.ImageDraw, text: object, font: Font, left: float, width: float, y: float,
             fill: object, **options: Any) -> None:
    """Draw one run centered inside a horizontal span."""
    value = fit(draw, text, font, width)
    draw.text((left + (width - text_width(draw, value, font)) / 2, y), value, font=font, fill=fill, **options)


def right_aligned(draw: ImageDraw.ImageDraw, text: object, font: Font, right: float, y: float, fill: object) -> None:
    """Draw one run that ends at the right edge."""
    value = str(text or "")
    draw.text((right - text_width(draw, value, font), y), value, font=font, fill=fill)


def hex_color(value: object, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    """Read one six-digit hex color from provider data."""
    text = str(value or "").strip().lstrip("#")
    if len(text) == 6:
        try:
            return tuple(int(text[index:index + 2], 16) for index in (0, 2, 4))  # type: ignore[return-value]
        except ValueError:
            pass
    return fallback


def mapping(value: object) -> Mapping[str, Any]:
    """Return one mapping or an empty mapping."""
    return value if isinstance(value, Mapping) else {}


def records(value: object) -> tuple[Mapping[str, Any], ...]:
    """Return the mapping entries of one list."""
    return tuple(entry for entry in value if isinstance(entry, Mapping)) if isinstance(value, (list, tuple)) else ()


def shorten_status(status: object) -> str:
    """Apply the original status abbreviations to an explicit status string."""
    value = " ".join(str(status or "").upper().replace(" - ", " ").split())
    return value.replace("/OT", " OT").replace("HALFTIME", "HALF").replace("DELAY", "DLY")


def blink(seconds: float) -> bool:
    """Return the original half-second animation phase."""
    return int(seconds * 10) % 10 < 5


def hockey_stick(draw: ImageDraw.ImageDraw, cx: int, cy: int) -> None:
    """Draw the original eight pixel hockey stick."""
    wood, tape = (150, 75, 0), (255, 255, 255)
    pattern = ("00000110", "00000110", "00000110", "00001110", "00001100", "12211100", "12211000", "00000000")
    for y, row in enumerate(pattern):
        for x, value in enumerate(row):
            if value == "1":
                draw.point((cx - 4 + x, cy - 4 + y), fill=wood)
            elif value == "2":
                draw.point((cx - 4 + x, cy - 4 + y), fill=tape)


def football(draw: ImageDraw.ImageDraw, x: int, y: int) -> None:
    """Draw the original possession football."""
    draw.ellipse((x - 3, y, x + 3, y + 4), fill=BALL_BROWN)
    draw.line((x, y + 1, x, y + 3), fill=WHITE)


def baseball(draw: ImageDraw.ImageDraw, x: int, y: int) -> None:
    """Draw the original batting baseball."""
    draw.ellipse((x - 2, y, x + 2, y + 4), fill=WHITE)
    draw.point((x - 1, y + 1), fill=(255, 0, 0))
    draw.point((x + 1, y + 3), fill=(255, 0, 0))


def weather_icon(draw: ImageDraw.ImageDraw, icon: object, x: int, y: int, seconds: float, *, scale: float = 1.0) -> None:
    """Draw the original 24 pixel weather icon, scaled for forecast columns."""
    name = str(icon or "cloud").lower()
    offset = 0 if blink(seconds) else 1

    def box(left: float, top: float, right: float, bottom: float) -> tuple[int, int, int, int]:
        return (round(x + left * scale), round(y + top * scale), round(x + right * scale), round(y + bottom * scale))

    def line(left: float, top: float, right: float, bottom: float, fill: object) -> None:
        draw.line(box(left, top, right, bottom), fill=fill)

    if "storm" in name or "rain" in name or "snow" in name:
        draw.ellipse(box(2, 4, 22, 14), fill=RAIN_CLOUD)
        draw.ellipse(box(6, 0, 18, 10), fill=RAIN_CLOUD)
        drop = WHITE if "snow" in name else RAIN
        for column, base, sign in ((6, 16, 1), (12, 14, -1), (18, 16, 1)):
            top = base + sign * offset
            if "snow" in name:
                draw.point(box(column, top + 1, column, top + 1)[:2], fill=drop)
            else:
                line(column, top, column, top + 2, drop)
        if "storm" in name:
            line(10, 10, 8, 16, YELLOW)
            line(8, 16, 12, 22, YELLOW)
    elif "moon" in name or "night" in name:
        draw.ellipse(box(4, 4, 20, 20), fill=(230, 230, 200))
        draw.ellipse(box(9, 1, 25, 17), fill=(0, 0, 0))
    elif "sun" in name or "clear" in name:
        draw.ellipse(box(4, 4, 20, 20), fill=SUN)
        line(12, 0, 12, 3, SUN)
        line(12, 21, 12, 24, SUN)
        line(0, 12, 3, 12, SUN)
        line(21, 12, 24, 12, SUN)
    else:
        draw.ellipse(box(2, 6, 22, 18), fill=CLOUD)
        draw.ellipse(box(6, 2, 18, 14), fill=CLOUD)
        if "partly" in name:
            draw.ellipse(box(16, -2, 26, 8), fill=SUN)


def paste_rgba(canvas: Image.Image, image: Image.Image | None, xy: tuple[int, int]) -> bool:
    """Paste one prepared image with its alpha mask."""
    if image is None:
        return False
    rgba = image.convert("RGBA")
    canvas.paste(rgba, xy, rgba)
    return True
