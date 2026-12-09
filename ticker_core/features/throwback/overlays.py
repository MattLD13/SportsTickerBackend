"""Draw score alerts and news in the original ticker style.

The original controller moved between pages on its 128 pixel panel in 32 steps of
four pixels, one step every 0.04 seconds. Both overlays use that 1.28 second slide
for their entry and exit at their own width. The runtime owns their durations.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from PIL import Image, ImageDraw

from ticker_core.features.alerts.renderer import news_banner_duration
from ticker_core.features.sports.logo_rendering import get_prepared_team_logo
from ticker_core.features.sports.logo_visibility import LogoOutlineMode, paste_team_logo
from ticker_core.runtime.model import DEFAULT_SCORE_ALERT_DURATION

from .cards import LogoSource
from .drawing import (
    PANEL_H,
    PANEL_W,
    STATUS_GREY,
    WHITE,
    YELLOW,
    ThrowbackFonts,
    blink,
    centered,
    fit,
    hex_color,
)

PAGE_STEPS = 32
PAGE_STEP_SECONDS = 0.04
NEWS_W = 192


def page_travel(elapsed: float, duration: float, width: int) -> int:
    """Return the hidden width of a page that slides in and out in the original steps."""
    step = width / PAGE_STEPS
    slide = PAGE_STEPS * PAGE_STEP_SECONDS
    if elapsed < slide:
        return width - round(int(elapsed / PAGE_STEP_SECONDS) * step)
    if elapsed > duration - slide:
        return min(width, round(int((elapsed - (duration - slide)) / PAGE_STEP_SECONDS) * step))
    return 0


class ThrowbackScoreAlerts:
    """Draw one score alert as a flashing original style page."""

    def __init__(self, fonts: ThrowbackFonts, team_logos: LogoSource) -> None:
        self._fonts = fonts
        self._team_logos = team_logos

    def render(self, alert: Mapping[str, Any], elapsed: float, under: Image.Image | None = None) -> Image.Image:
        """Slide the alert page over the previous frame like an original page change."""
        page = self.page(alert, elapsed)
        travel = page_travel(elapsed, DEFAULT_SCORE_ALERT_DURATION, PANEL_W)
        frame = Image.new("RGB", (PANEL_W, PANEL_H), "black")
        if under is not None:
            frame.paste(under.convert("RGB").crop((0, 0, PANEL_W, PANEL_H)), (-(PANEL_W - travel), 0))
        frame.paste(page, (travel, 0))
        return frame

    def page(self, alert: Mapping[str, Any], elapsed: float) -> Image.Image:
        """Draw the alert headline, scoring team, and new score."""
        image = Image.new("RGBA", (PANEL_W, PANEL_H), (0, 0, 0, 255))
        draw = ImageDraw.Draw(image)
        fonts = self._fonts
        color = hex_color(alert.get("team_color"), YELLOW)
        draw.rectangle((0, 0, PANEL_W - 1, PANEL_H - 1), outline=color)
        logo = get_prepared_team_logo(self._team_logos, str(alert.get("team_logo") or "") or None, (24, 24),
                                      alert.get("team_logo_rendering"))
        if logo is not None:
            paste_team_logo(image, logo, (4, 4), outline_mode=LogoOutlineMode.SCROLL)
        else:
            draw.text((4, 10), str(alert.get("team_abbr") or "")[:3], font=fonts.font, fill=WHITE)
        headline = str(alert.get("headline") or "SCORE").upper()
        if blink(elapsed):
            centered(draw, headline, fonts.big, 32, 192, 1, YELLOW)
        detail = " ".join(str(alert.get(key) or "").strip() for key in ("player", "data")).strip().upper()
        centered(draw, detail, fonts.micro, 32, 192, 21, STATUS_GREY)
        scorer = str(alert.get("team_abbr") or "").upper()
        teams = ((str(alert.get("away_abbr") or ""), alert.get("away_score")),
                 (str(alert.get("home_abbr") or ""), alert.get("home_score")))
        for index, (abbr, score) in enumerate(teams):
            y = 1 + index * 12
            fill = YELLOW if abbr.upper() == scorer else WHITE
            draw.text((236, y), abbr.upper()[:4], font=fonts.font, fill=fill)
            score_text = "" if score is None else str(score)
            draw.text((PANEL_W - 52 - draw.textlength(score_text, font=fonts.font), y), score_text, font=fonts.font, fill=fill)
        centered(draw, str(alert.get("status") or "").upper(), fonts.micro, 332, 50, 22, STATUS_GREY)
        return image.convert("RGB")


class ThrowbackNews:
    """Slide one news page over the left half of the active frame."""

    def __init__(self, fonts: ThrowbackFonts) -> None:
        self._fonts = fonts

    def apply(self, frame: Image.Image, item: Mapping[str, Any], elapsed: float) -> Image.Image:
        """Return the frame with the news page in its current slide position."""
        travel = page_travel(elapsed, news_banner_duration(item), NEWS_W)
        output = frame.convert("RGB")
        output.paste(self.page(item), (-travel, 0))
        return output

    def page(self, item: Mapping[str, Any]) -> Image.Image:
        """Draw the news kind and up to two lines of text."""
        image = Image.new("RGB", (NEWS_W, PANEL_H), "black")
        draw = ImageDraw.Draw(image)
        fonts = self._fonts
        kind = str(item.get("impact_tier") or item.get("kind") or "NEWS").replace("_", " ").upper()
        teams = " > ".join(value for value in (str(item.get("from_abbr") or ""), str(item.get("to_abbr") or "")) if value)
        draw.text((2, -1), fit(draw, f"{kind}  {teams}".strip(), fonts.font, NEWS_W - 4), font=fonts.font, fill=YELLOW)
        for index, line in enumerate(_wrap(draw, str(item.get("text") or ""), fonts.tiny, NEWS_W - 4, 2)):
            draw.text((2, 10 + index * 10), line, font=fonts.tiny, fill=WHITE)
        draw.line((NEWS_W - 1, 0, NEWS_W - 1, PANEL_H - 1), fill=STATUS_GREY)
        return image


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: Any, width: int, lines: int) -> list[str]:
    result: list[str] = []
    current = ""
    for word in text.upper().split():
        candidate = f"{current} {word}".strip()
        if draw.textlength(candidate, font=font) <= width:
            current = candidate
            continue
        if current:
            result.append(current)
        current = fit(draw, word, font, width)
        if len(result) == lines:
            break
    if current and len(result) < lines:
        result.append(current)
    return result[:lines]
