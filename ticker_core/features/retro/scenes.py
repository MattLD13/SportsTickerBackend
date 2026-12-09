"""Draw full 384x32 scenes as one terminal screen of 64 columns and 4 rows.

Large values use the same 5x7 cells at two or three times their size.
Prompts start with ">" and the active line ends in a blinking block cursor.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from PIL import Image, ImageDraw

from ticker_core.features.flight.renderer import FlightRenderer
from ticker_core.features.throwback.cards import hockey_badge, sport_kind, team_side
from ticker_core.features.throwback.drawing import mapping, records, shorten_status, weather_icon

from .cards import RetroCards, bases, game_detail
from .glyphs import CELL_W, text_width
from .screen import (
    AMBER,
    BLACK,
    DIM,
    MID,
    PANEL_W,
    PHOSPHOR,
    ROW_H,
    LogoSource,
    canvas,
    center_text,
    cursor,
    inverse_bar,
    meter,
    paste_sprite,
    placeholder,
    right_text,
    scanlines,
    sprite,
    team_sprite,
    text,
)

_CONDITIONS = (("storm", "STORM"), ("snow", "SNOW"), ("rain", "RAIN"), ("partly", "PT CLOUD"),
               ("cloud", "CLOUDY"), ("sun", "SUNNY"), ("clear", "CLEAR"), ("moon", "CLEAR"), ("night", "CLEAR"))


def _clock_label(now: datetime, pattern: str) -> str:
    value = now.strftime(pattern)
    return value[1:] if value.startswith("0") else value


def condition(icon: object) -> str:
    """Return the terminal word for one explicit weather icon value."""
    name = str(icon or "").lower()
    return next((word for key, word in _CONDITIONS if key in name), "--")


def weather_sprite(icon: str, seconds: float, cells: int = 12) -> Image.Image | None:
    """Draw the original weather icon and reduce it to a blocky EGA sprite."""
    source = Image.new("RGBA", (26, 26), (0, 0, 0, 0))
    weather_icon(ImageDraw.Draw(source), icon, 1, 1, seconds)
    return sprite(source, cells)


class RetroScenes:
    """Render static content families as full terminal screens."""

    def __init__(self, cards: RetroCards, team_logos: LogoSource, logos: LogoSource) -> None:
        self._cards = cards
        self._team_logos = team_logos
        self._logos = logos

    def clock(self, now: datetime) -> Image.Image:
        """Draw a system prompt beside a large clock."""
        image, draw = canvas()
        seconds = now.timestamp()
        text(draw, 2, 0, "> DATE", MID)
        text(draw, 2, ROW_H, now.strftime("%a %d-%b-%Y"), PHOSPHOR)
        text(draw, 2, ROW_H * 2, "> TIME", MID)
        cursor(draw, 2, ROW_H * 3, seconds)
        clock = _clock_label(now, "%I:%M:%S")
        right_text(draw, PANEL_W - 34, 5, clock, PHOSPHOR, scale=3)
        text(draw, PANEL_W - 28, 5, now.strftime("%p"), PHOSPHOR, scale=2)
        text(draw, PANEL_W - 28, 22, now.strftime("%Z") or "", DIM)
        return scanlines(image)

    def empty(self, now: datetime) -> Image.Image:
        """Draw the idle prompt when no content is ready."""
        image, draw = canvas()
        text(draw, 2, 0, f"READY. {_clock_label(now, '%I:%M %p')}", DIM)
        end = text(draw, 2, ROW_H, "> NO GAMES SCHEDULED", MID)
        cursor(draw, end + CELL_W, ROW_H, now.timestamp(), MID)
        return scanlines(image)

    def weather(self, item: Mapping[str, Any], now: datetime) -> Image.Image:
        """Draw current conditions, details, and a four day forecast table."""
        image, draw = canvas()
        seconds = now.timestamp()
        situation = mapping(item.get("situation"))
        stats = mapping(situation.get("stats"))
        forecast = records(situation.get("forecast"))
        icon = str(situation.get("icon") or item.get("icon") or "cloud")
        if situation.get("is_day") is not None and not int(situation.get("is_day") or 0) and icon in {"sun", "clear"}:
            icon = "moon"
        today = forecast[0] if forecast else {}
        paste_sprite(image, weather_sprite(icon, seconds), (2, ROW_H))
        text(draw, 2, 0, f"> {item.get('away_abbr') or 'CITY'}", MID, width=124)
        temperature = str(item.get("home_abbr") or "--").replace("°", "")
        end = text(draw, 30, 11, temperature, PHOSPHOR, scale=2)
        text(draw, end, 11, "°", PHOSPHOR)
        rows = (
            ("HI/LO", f"{today.get('high', '--')}/{today.get('low', '--')}"),
            ("FEELS", f"{stats.get('feels', '--')}°"),
            ("WIND", str(stats.get("wind", "--"))),
            ("HUM", f"{stats.get('humidity', '--')}%"),
        )
        extra = (("UV", str(stats.get("uv", "--"))), ("AQI", str(stats.get("aqi", "--"))),
                 ("SKY", condition(icon)), ("", ""))
        for index, ((label, value), (label2, value2)) in enumerate(zip(rows, extra)):
            y = index * ROW_H
            text(draw, 92, y, label, MID)
            text(draw, 128, y, value, PHOSPHOR, width=48)
            text(draw, 182, y, label2, MID)
            text(draw, 206, y, value2, PHOSPHOR, width=54)
        draw.line((264, 0, 264, 31), fill=DIM)
        for index, day in enumerate(forecast[1:5]):
            y = index * ROW_H
            label = (now + timedelta(days=index + 1)).strftime("%a")
            text(draw, 270, y, label, MID)
            text(draw, 294, y, f"{day.get('high', '--')}/{day.get('low', '--')}", PHOSPHOR, width=42)
            text(draw, 336, y, condition(day.get("icon")), MID, width=48)
        return scanlines(image)

    def music(self, item: Mapping[str, Any], now: datetime) -> Image.Image:
        """Draw the cover sprite, track lines, and a block progress meter."""
        image, draw = canvas()
        seconds = now.timestamp()
        situation = mapping(item.get("situation"))
        cover = sprite(self._logos.get(str(item.get("cover") or item.get("home_logo") or "") or None, (42, 42)), 14)
        if not paste_sprite(image, cover, (2, 2)):
            placeholder(draw, 2, 2, 28, "♪")
        playing = bool(item.get("is_playing", situation.get("is_playing", False)))
        duration = max(1.0, _number(item.get("duration", situation.get("duration")), 1.0))
        progress = _number(item.get("progress", situation.get("progress")), 0.0)
        fetched = _number(item.get("fetch_ts", situation.get("fetch_ts")), seconds)
        position = min(duration, progress + max(0.0, seconds - fetched) if playing else progress)
        left = 38
        text(draw, left, 0, "> PLAY" if playing else "> PAUSE", MID)
        times = f"{_minutes(position)}/{_minutes(duration)}"
        right_text(draw, PANEL_W - 2, 0, times, MID)
        text(draw, left, ROW_H, item.get("name") or item.get("away_abbr") or "UNKNOWN", PHOSPHOR, width=PANEL_W - left - 2)
        text(draw, left, ROW_H * 2, item.get("artist") or item.get("home_abbr") or "", MID, width=PANEL_W - left - 2)
        cells = (PANEL_W - left - 2) // CELL_W - 4
        end = meter(draw, left, ROW_H * 3, cells, position / duration)
        if playing:
            cursor(draw, end + CELL_W, ROW_H * 3, seconds)
        return scanlines(image)

    def flight(self, item: Mapping[str, Any]) -> Image.Image:
        """Draw one tracked flight as a terminal readout with a progress meter."""
        image, draw = canvas()
        delayed = bool(item.get("is_delayed")) or _integer(item.get("delay_min")) > 0
        logo = sprite(self._logos.get(FlightRenderer._logo_url(dict(item)) or None, (24, 24)), 12)
        left = 30 if paste_sprite(image, logo, (2, ROW_H)) else 2
        text(draw, 2, 0, f"> TRACK {item.get('guest_name') or 'FLIGHT'}", MID, width=124)
        text(draw, left, 11, item.get("id") or "", PHOSPHOR, scale=2, width=128 - left)
        status = str(item.get("status") or "")
        if delayed:
            status = f"{status} +{_integer(item.get('delay_min'))}M"
        text(draw, 130, 0, "ROUTE", MID)
        text(draw, 166, 0, item.get("route") or "--", PHOSPHOR, width=96)
        text(draw, 130, ROW_H, "ALT", MID)
        text(draw, 166, ROW_H, f"{_integer(item.get('alt')):,}FT", PHOSPHOR)
        text(draw, 130, ROW_H * 2, "SPD", MID)
        text(draw, 166, ROW_H * 2, f"{_integer(item.get('speed'))}MPH", PHOSPHOR)
        text(draw, 130, ROW_H * 3, "ETA", MID)
        text(draw, 166, ROW_H * 3, item.get("eta_str") or "--", PHOSPHOR, width=96)
        progress = max(0, min(100, _integer(item.get("progress"))))
        text(draw, 268, 0, "STATUS", MID)
        text(draw, 268, ROW_H, status, AMBER if delayed else PHOSPHOR, width=PANEL_W - 270)
        text(draw, 268, ROW_H * 2, f"PROGRESS {progress}%", MID)
        meter(draw, 268, ROW_H * 3, (PANEL_W - 270) // CELL_W - 2, progress / 100)
        return scanlines(image)

    def airport(self, item: Mapping[str, Any]) -> Image.Image:
        """Draw the airport conditions with arrival and departure tables."""
        image, draw = canvas()
        weather = mapping(item.get("weather"))
        text(draw, 2, 0, f"> {weather.get('city') or 'AIRPORT'}", MID, width=120)
        text(draw, 2, 9, weather.get("iata") or "", PHOSPHOR, scale=2, width=72)
        text(draw, 76, 9, weather.get("away_abbr") or "", AMBER, width=48)
        text(draw, 2, ROW_H * 3, weather.get("status") or "", MID, width=120)
        for left, title, rows in ((128, "ARRIVALS", item.get("arrivals")), (256, "DEPARTURES", item.get("departures"))):
            inverse_bar(draw, left, left + 125, 0, MID)
            text(draw, left + 1, 0, title, BLACK)
            for index, row in enumerate(records(rows)[:3]):
                y = ROW_H * (index + 1)
                status = str(row.get("status") or "").upper()
                warning = "DELAY" in status or "CANCEL" in status
                text(draw, left + 1, y, row.get("flight_number") or "", PHOSPHOR, width=40)
                text(draw, left + 44, y, row.get("airport_code") or "", MID, width=18)
                right_text(draw, left + 124, y, status[:9], AMBER if warning else PHOSPHOR)
        return scanlines(image)

    def pinned(self, game: Mapping[str, Any], now: datetime) -> Image.Image:
        """Draw one pinned game with large scores and its live detail."""
        image, draw = canvas()
        kind = sport_kind(game)
        state = str(game.get("state") or "")
        active = state == "in"
        situation = mapping(game.get("situation"))
        detail, warning = game_detail(kind, active, situation)
        possession = team_side(game, situation.get("activeTeam")) if active and kind in {"football", "baseball"} else None
        badge = hockey_badge(situation) if active and kind == "hockey" else None
        if badge is not None:
            possession = team_side(game, badge[1])
        for side, sprite_x in (("away", 2), ("home", PANEL_W - 26)):
            abbr = str(game.get(f"{side}_abbr") or "")
            if not paste_sprite(image, team_sprite(self._team_logos, game, side), (sprite_x, 4)):
                placeholder(draw, sprite_x, 4, 24, abbr[:3])
            score = str(game.get(f"{side}_score", 0)) if state != "pre" else ""
            marker = "◄" if side == "away" else "►"
            if side == "away":
                text(draw, 30, 0, abbr, MID, width=60)
                end = text(draw, 30, 11, score, PHOSPHOR, scale=2)
                if possession == side:
                    text(draw, end + 2, 15, marker, AMBER)
            else:
                right_text(draw, PANEL_W - 31, 0, abbr, MID)
                left = right_text(draw, PANEL_W - 31, 11, score, PHOSPHOR, scale=2)
                if possession == side:
                    text(draw, left - 2 - CELL_W, 15, "◄", AMBER)
        fill = AMBER if warning else PHOSPHOR if active else MID
        inverse_bar(draw, 96, 287, 0, fill)
        center_text(draw, 96, 192, 0, shorten_status(game.get("status")), BLACK)
        long_detail = _long_detail(kind, active, situation) or detail
        center_text(draw, 96, 192, ROW_H + 3, long_detail, AMBER if warning else PHOSPHOR)
        if kind == "baseball" and active:
            bases(draw, situation, 192 + text_width(long_detail) // 2 + 6, ROW_H + 1)
        footer = _footer(kind, situation)
        end = center_text(draw, 96, 192, ROW_H * 3, footer, MID) if footer else 0
        if active and footer:
            cursor(draw, end + CELL_W, ROW_H * 3, now.timestamp(), MID)
        elif active:
            cursor(draw, 189, ROW_H * 3, now.timestamp(), MID)
        return scanlines(image)


def _long_detail(kind: str, active: bool, situation: Mapping[str, Any]) -> str:
    if not active:
        return ""
    if kind == "football":
        return str(situation.get("downDistFull") or situation.get("downDist") or "")
    if kind == "hockey":
        badge = hockey_badge(situation)
        if badge is not None:
            return "EMPTY NET" if badge[0] == "EN" else "POWER PLAY" if badge[0] == "PP" else f"POWER PLAY {badge[0]}"
    if kind == "baseball":
        return f"{situation.get('balls', 0)}-{situation.get('strikes', 0)}  {situation.get('outs', 0)} OUT"
    return ""


def _footer(kind: str, situation: Mapping[str, Any]) -> str:
    if kind == "baseball" and situation.get("batter_name"):
        batter = f"AB {situation.get('batter_name')} {situation.get('batter_h', 0)}-{situation.get('batter_ab', 0)}"
        pitcher = f"P {situation.get('pitcher_name')}" if situation.get("pitcher_name") else ""
        return f"{batter}  {pitcher}".strip()
    return ""


def _number(value: object, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _integer(value: object) -> int:
    try:
        return int(float(str(value).replace(",", "")))
    except (TypeError, ValueError):
        return 0


def _minutes(seconds: float) -> str:
    whole = max(0, int(seconds))
    return f"{whole // 60}:{whole % 60:02d}"
