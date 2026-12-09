"""Draw score alerts and news as terminal output.

A score alert turns the screen off and on like a CRT: the old frame collapses
to one line, then the alert opens from that line. The alert text types in at a
fixed rate behind a block cursor. At the end, the alert collapses again.
News types into a 192 pixel window on the left, then clears from the bottom row.
The runtime owns both durations.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from PIL import Image, ImageDraw

from ticker_core.features.alerts.renderer import news_banner_duration
from ticker_core.features.throwback.drawing import hex_color
from ticker_core.runtime.model import DEFAULT_SCORE_ALERT_DURATION

from .glyphs import CELL_W, terminal_text
from .screen import (
    AMBER,
    BLACK,
    MID,
    PANEL_H,
    PANEL_W,
    PHOSPHOR,
    ROW_H,
    LogoSource,
    canvas,
    cursor,
    ega,
    inverse_bar,
    paste_sprite,
    placeholder,
    right_text,
    scanlines,
    team_sprite,
    text,
)

CRT_SECONDS = 0.24
TYPE_RATE = 40.0
NEWS_W = 192
NEWS_CELLS = (NEWS_W - 4) // CELL_W
NEWS_CLEAR_SECONDS = 0.3


def crt_height(elapsed: float, duration: float) -> int:
    """Return the visible alert height while the CRT opens and closes."""
    opening = (elapsed - CRT_SECONDS) / CRT_SECONDS
    closing = (duration - elapsed) / CRT_SECONDS
    ratio = max(0.0, min(1.0, opening, closing))
    return round(PANEL_H * ratio)


def typed(value: str, elapsed: float, start: float = 0.0) -> str:
    """Return the part of one text run that the terminal has typed."""
    return value[: max(0, int((elapsed - start) * TYPE_RATE))]


def _squeeze(image: Image.Image, height: int) -> Image.Image:
    """Collapse one frame toward its center line like a CRT that powers off."""
    frame = Image.new("RGB", (PANEL_W, PANEL_H), BLACK)
    if height <= 1:
        ImageDraw.Draw(frame).line((0, PANEL_H // 2, PANEL_W - 1, PANEL_H // 2), fill=PHOSPHOR)
        return frame
    frame.paste(image.resize((PANEL_W, height), Image.Resampling.NEAREST), (0, (PANEL_H - height) // 2))
    return frame


class RetroScoreAlerts:
    """Draw one score alert as typed terminal output between CRT transitions."""

    def __init__(self, team_logos: LogoSource) -> None:
        self._team_logos = team_logos

    def render(self, alert: Mapping[str, Any], elapsed: float, under: Image.Image | None = None) -> Image.Image:
        """Close the previous frame, then open and type the alert page."""
        if elapsed < CRT_SECONDS:
            previous = under.convert("RGB").crop((0, 0, PANEL_W, PANEL_H)) if under is not None else canvas()[0]
            return _squeeze(previous, round(PANEL_H * (1 - elapsed / CRT_SECONDS)))
        height = crt_height(elapsed, DEFAULT_SCORE_ALERT_DURATION)
        page = self.page(alert, elapsed - CRT_SECONDS)
        return page if height >= PANEL_H else _squeeze(page, height)

    def page(self, alert: Mapping[str, Any], elapsed: float) -> Image.Image:
        """Draw the team sprite, typed headline and detail, and the score table."""
        image, draw = canvas()
        color = ega(hex_color(alert.get("team_color"), AMBER))
        draw.rectangle((0, 0, 1, PANEL_H - 1), fill=color)
        draw.rectangle((PANEL_W - 2, 0, PANEL_W - 1, PANEL_H - 1), fill=color)
        scorer = str(alert.get("team_abbr") or "").upper()
        if not paste_sprite(image, team_sprite(self._team_logos, alert, "team"), (5, 4)):
            placeholder(draw, 5, 4, 24, scorer[:3])
        headline = terminal_text(alert.get("headline") or "SCORE")
        detail = terminal_text(" ".join(str(alert.get(key) or "").strip() for key in ("player", "data")).strip())
        shown = typed(headline, elapsed)
        end = text(draw, 34, 1, shown, PHOSPHOR, scale=2, width=208)
        later = len(headline) / TYPE_RATE
        line = typed(detail, elapsed, later)
        detail_end = text(draw, 34, ROW_H * 3, line, MID, width=208)
        if len(shown) < len(headline):
            cursor(draw, end + 2, 1, 0.0)
        else:
            cursor(draw, detail_end + CELL_W if line else 34, ROW_H * 3, elapsed)
        teams = ((str(alert.get("away_abbr") or ""), alert.get("away_score")),
                 (str(alert.get("home_abbr") or ""), alert.get("home_score")))
        for index, (abbr, score) in enumerate(teams):
            y = ROW_H * index
            value = "" if score is None else str(score)
            fill = PHOSPHOR
            if abbr.upper() == scorer:
                inverse_bar(draw, 254, PANEL_W - 6, y, PHOSPHOR)
                fill = BLACK
            text(draw, 256, y, abbr, fill, width=40)
            right_text(draw, PANEL_W - 8, y, value, fill)
        text(draw, 256, ROW_H * 3, alert.get("status") or "", MID, width=PANEL_W - 264)
        return scanlines(image)


class RetroNews:
    """Type one news item into a terminal window over the left side of the frame."""

    def apply(self, frame: Image.Image, item: Mapping[str, Any], elapsed: float) -> Image.Image:
        """Return the frame with the news window in its current typed state."""
        output = frame.convert("RGB")
        rows = news_rows(elapsed, news_banner_duration(item))
        output.paste(self.page(item, elapsed, rows), (0, 0))
        return output

    def page(self, item: Mapping[str, Any], elapsed: float, rows: int = 4) -> Image.Image:
        """Draw the news header and the typed lines of the text."""
        image, draw = canvas(NEWS_W)
        kind = str(item.get("impact_tier") or item.get("kind") or "NEWS").replace("_", " ")
        teams = ">".join(value for value in (str(item.get("from_abbr") or ""), str(item.get("to_abbr") or "")) if value)
        lines = wrap(str(item.get("text") or ""), NEWS_CELLS, 3)
        if rows > 0:
            inverse_bar(draw, 0, NEWS_W - 2, 0, AMBER)
            text(draw, 1, 0, f"{kind} {teams}".strip(), BLACK, width=NEWS_W - 4)
        remaining = int(max(0.0, elapsed) * TYPE_RATE)
        end, last_row = 2, 1
        for index, line in enumerate(lines[: max(0, rows - 1)]):
            shown = line[:remaining]
            remaining -= len(shown)
            if not shown:
                break
            end, last_row = text(draw, 2, ROW_H * (index + 1), shown, PHOSPHOR), index + 1
        if rows == 4:
            cursor(draw, end + CELL_W if end > 2 else 2, ROW_H * last_row, elapsed)
        draw.line((NEWS_W - 1, 0, NEWS_W - 1, PANEL_H - 1), fill=MID)
        return scanlines(image)



def news_rows(elapsed: float, duration: float) -> int:
    """Return how many rows stay on screen while the window clears from the bottom."""
    left = duration - elapsed
    if left >= NEWS_CLEAR_SECONDS:
        return 4
    return max(0, int(4 * left / NEWS_CLEAR_SECONDS))


def wrap(value: str, cells: int, lines: int) -> list[str]:
    """Wrap one text into lines of whole words that fit a cell count."""
    result: list[str] = []
    current = ""
    for word in terminal_text(value).split():
        candidate = f"{current} {word}".strip()
        if len(candidate) <= cells:
            current = candidate
            continue
        if current:
            result.append(current)
        if len(result) == lines:
            return result
        current = word[:cells]
    if current and len(result) < lines:
        result.append(current)
    return result

