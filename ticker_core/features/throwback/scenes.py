"""Draw full 384x32 scenes with the original fonts, colors, and layout rules.

The original weather and clock scenes filled one 128 pixel panel. Each scene keeps
that 128 pixel block and uses the remaining width for current facts in the same style.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from PIL import Image, ImageDraw

from ticker_core.features.flight.renderer import FlightRenderer

from .cards import LogoSource, ThrowbackCards, hockey_badge, sport_kind, team_side
from .drawing import (
    AMPM_GREY,
    CLOCK_BLUE,
    DIM_BASE,
    DOWN_GREEN,
    EMPTY_GREY,
    GAIN,
    HIGH_RED,
    LOSS,
    LOW_BLUE,
    PANEL_H,
    PANEL_W,
    RED_ZONE,
    STATUS_GREY,
    WHITE,
    YELLOW,
    ThrowbackFonts,
    baseball,
    centered,
    fit,
    football,
    hockey_stick,
    mapping,
    paste_rgba,
    records,
    right_aligned,
    shorten_status,
    text_width,
    weather_icon,
)

MUSIC_GREEN = (30, 215, 96)
AMBER = (255, 170, 0)


def _canvas() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    image = Image.new("RGBA", (PANEL_W, PANEL_H), (0, 0, 0, 255))
    return image, ImageDraw.Draw(image)


def _clock_label(now: datetime, pattern: str) -> str:
    value = now.strftime(pattern)
    return value[1:] if value.startswith("0") else value


class ThrowbackScenes:
    """Render static content families as full original style scenes."""

    def __init__(self, fonts: ThrowbackFonts, cards: ThrowbackCards, team_logos: LogoSource, logos: LogoSource) -> None:
        self._fonts = fonts
        self._cards = cards
        self._team_logos = team_logos
        self._logos = logos

    def clock(self, now: datetime) -> Image.Image:
        """Port the original centered clock and add the date beside the meridiem."""
        image, draw = _canvas()
        centered(draw, _clock_label(now, "%I:%M:%S"), self._fonts.clock, 0, PANEL_W, 4, CLOCK_BLUE)
        centered(draw, f"{now.strftime('%p')}  {now.strftime('%a %b %d').upper()}", self._fonts.font, 0, PANEL_W, 20, AMPM_GREY)
        return image

    def empty(self, now: datetime) -> Image.Image:
        """Port the original dim no-games clock."""
        image, draw = _canvas()
        centered(draw, _clock_label(now, "%I:%M"), self._fonts.font, 0, PANEL_W, 10, EMPTY_GREY)
        return image

    def weather(self, item: Mapping[str, Any], now: datetime) -> Image.Image:
        """Port the original weather panel and continue with the forecast columns."""
        image, draw = _canvas()
        fonts = self._fonts
        seconds = now.timestamp()
        situation = mapping(item.get("situation"))
        stats = mapping(situation.get("stats"))
        forecast = records(situation.get("forecast"))
        icon = str(situation.get("icon") or item.get("icon") or "cloud")
        if situation.get("is_day") is not None and not int(situation.get("is_day") or 0) and icon in {"sun", "clear"}:
            icon = "moon"
        today = forecast[0] if forecast else {}
        weather_icon(draw, icon, 4, 4, seconds)
        draw.text((36, -1), str(item.get("away_abbr") or "CITY").upper()[:10], font=fonts.micro, fill=STATUS_GREY)
        temperature = str(item.get("home_abbr") or "--").replace("°", "")
        draw.text((36, 9), f"{temperature}°", font=fonts.big, fill=WHITE)
        draw.text((92, 1), f"H:{today.get('high', '--')}", font=fonts.tiny, fill=HIGH_RED)
        draw.text((92, 11), f"L:{today.get('low', '--')}", font=fonts.tiny, fill=LOW_BLUE)
        draw.text((92, 21), f"UV:{stats.get('uv', '--')}", font=fonts.tiny, fill=YELLOW)
        details = (("FEELS", f"{stats.get('feels', '--')}°"), ("WIND", f"{stats.get('wind', '--')}"),
                   ("HUM", f"{stats.get('humidity', '--')}%"), ("AQI", str(stats.get("aqi", "--"))))
        for index, (label, value) in enumerate(details):
            y = index * 8 - 1
            draw.text((128, y), label, font=fonts.micro, fill=STATUS_GREY)
            right_aligned(draw, value, fonts.micro, 166, y, WHITE)
        left, width = 172, (PANEL_W - 172) // 4
        for index, day in enumerate(forecast[1:5]):
            x = left + index * width
            label = (now + timedelta(days=index + 1)).strftime("%a").upper()
            centered(draw, label, fonts.micro, x, width, -1, STATUS_GREY)
            weather_icon(draw, day.get("icon"), x + 3, 9, seconds + index, scale=0.6)
            draw.text((x + 22, 8), str(day.get("high", "--")), font=fonts.tiny, fill=HIGH_RED)
            draw.text((x + 22, 19), str(day.get("low", "--")), font=fonts.tiny, fill=LOW_BLUE)
        return image

    def music(self, item: Mapping[str, Any], now: datetime) -> Image.Image:
        """Draw the current track with cover art, names, and elapsed time."""
        image, draw = _canvas()
        fonts = self._fonts
        situation = mapping(item.get("situation"))
        cover = self._logos.get(str(item.get("cover") or item.get("home_logo") or "") or None, (42, 42))
        if cover is not None:
            paste_rgba(image, cover.resize((30, 30), Image.Resampling.LANCZOS), (1, 1))
        else:
            draw.rectangle((1, 1, 30, 30), outline=DIM_BASE)
            centered(draw, "♪", fonts.big, 1, 30, 5, MUSIC_GREEN)
        playing = bool(item.get("is_playing", situation.get("is_playing", False)))
        duration = max(1.0, _number(item.get("duration", situation.get("duration")), 1.0))
        progress = _number(item.get("progress", situation.get("progress")), 0.0)
        fetched = _number(item.get("fetch_ts", situation.get("fetch_ts")), now.timestamp())
        position = min(duration, progress + max(0.0, now.timestamp() - fetched) if playing else progress)
        times = f"{_minutes(position)} / {_minutes(duration)}"
        right = PANEL_W - 2
        times_left = right - text_width(draw, times, fonts.micro)
        draw.text((36, -1), fit(draw, item.get("name") or item.get("away_abbr") or "UNKNOWN", fonts.font, times_left - 44), font=fonts.font, fill=WHITE)
        draw.text((36, 11), fit(draw, item.get("artist") or item.get("home_abbr") or "", fonts.tiny, PANEL_W - 40), font=fonts.tiny, fill=STATUS_GREY)
        draw.text((times_left, 0), times, font=fonts.micro, fill=STATUS_GREY)
        if playing:
            draw.polygon(((36, 23), (36, 29), (40, 26)), fill=MUSIC_GREEN)
        else:
            draw.rectangle((36, 23, 37, 29), fill=MUSIC_GREEN)
            draw.rectangle((39, 23, 40, 29), fill=MUSIC_GREEN)
        draw.rectangle((46, 25, right, 27), fill=DIM_BASE)
        draw.rectangle((46, 25, 46 + round((right - 46) * position / duration), 27), fill=MUSIC_GREEN)
        return image

    def flight(self, item: Mapping[str, Any]) -> Image.Image:
        """Draw one tracked flight like the original weather block and its stats."""
        image, draw = _canvas()
        fonts = self._fonts
        delayed = bool(item.get("is_delayed")) or _integer(item.get("delay_min")) > 0
        accent = LOSS if delayed else GAIN if item.get("is_live") else AMBER
        logo_url = FlightRenderer._logo_url(dict(item))
        left = 28 if paste_rgba(image, self._logos.get(logo_url or None, (22, 22)), (2, 5)) else 2
        draw.text((left, -1), str(item.get("guest_name") or "FLIGHT").upper()[:14], font=fonts.micro, fill=STATUS_GREY)
        draw.text((left, 8), str(item.get("id") or "").upper(), font=fonts.big, fill=WHITE)
        route = str(item.get("route") or "").upper()
        centered(draw, route, fonts.big, 128, 128, 1, WHITE)
        status = str(item.get("status") or "").upper()
        if delayed:
            status = f"{status} +{_integer(item.get('delay_min'))}M"
        centered(draw, status, fonts.micro, 128, 128, 20, accent)
        stats = (("ALT", f"{_integer(item.get('alt')):,}FT"), ("SPD", f"{_integer(item.get('speed'))}MPH"),
                 ("ETA", str(item.get("eta_str") or "--")))
        for index, (label, value) in enumerate(stats):
            y = index * 9
            draw.text((262, y), label, font=fonts.tiny, fill=STATUS_GREY)
            right_aligned(draw, value, fonts.tiny, PANEL_W - 2, y, WHITE)
        progress = max(0, min(100, _integer(item.get("progress"))))
        draw.line((2, 30, PANEL_W - 3, 30), fill=DIM_BASE)
        draw.line((2, 30, 2 + round((PANEL_W - 5) * progress / 100), 30), fill=accent)
        return image

    def airport(self, item: Mapping[str, Any]) -> Image.Image:
        """Draw the airport weather block with arrival and departure rows."""
        image, draw = _canvas()
        fonts = self._fonts
        weather = mapping(item.get("weather"))
        draw.text((2, -1), str(weather.get("city") or "AIRPORT").upper()[:14], font=fonts.micro, fill=STATUS_GREY)
        draw.text((2, 8), str(weather.get("iata") or "").upper(), font=fonts.big, fill=WHITE)
        draw.text((64, 9), str(weather.get("away_abbr") or ""), font=fonts.font, fill=YELLOW)
        draw.text((64, 21), str(weather.get("status") or "").upper()[:12], font=fonts.micro, fill=STATUS_GREY)
        for left, title, rows in ((128, "ARRIVALS", item.get("arrivals")), (256, "DEPARTURES", item.get("departures"))):
            draw.text((left, -1), title, font=fonts.micro, fill=YELLOW)
            for index, row in enumerate(records(rows)[:3]):
                y = 7 + index * 8
                status = str(row.get("status") or "").upper()
                color = LOSS if "DELAY" in status or "CANCEL" in status else GAIN
                draw.text((left, y), str(row.get("flight_number") or "").upper()[:7], font=fonts.micro, fill=WHITE)
                draw.text((left + 36, y), str(row.get("airport_code") or "").upper()[:3], font=fonts.micro, fill=STATUS_GREY)
                right_aligned(draw, fit(draw, status, fonts.micro, 66), fonts.micro, left + 124, y, color)
        return image

    def pinned(self, game: Mapping[str, Any]) -> Image.Image:
        """Draw one pinned game as an enlarged original card with live detail."""
        image, draw = _canvas()
        fonts = self._fonts
        kind = sport_kind(game)
        active = str(game.get("state") or "") == "in"
        situation = mapping(game.get("situation"))
        possession = team_side(game, situation.get("activeTeam")) if kind in {"football", "baseball"} else None
        badge = hockey_badge(situation) if kind == "hockey" and active else None
        sides = {"away": (4, 32, "left"), "home": (356, PANEL_W - 33, "right")}
        for side, (logo_x, text_x, align) in sides.items():
            self._cards.team_logo(image, draw, game, side, (logo_x, 4), 24)
            abbr = str(game.get(f"{side}_abbr") or "")
            score = str(game.get(f"{side}_score", 0)) if str(game.get("state") or "") != "pre" else ""
            if align == "left":
                draw.text((text_x, 0), abbr, font=fonts.font, fill=STATUS_GREY)
                draw.text((text_x, 11), score, font=fonts.big, fill=WHITE)
            else:
                right_aligned(draw, abbr, fonts.font, text_x, 0, STATUS_GREY)
                right_aligned(draw, score, fonts.big, text_x, 11, WHITE)
        icon_y = 26
        if active and possession is not None:
            x = 16 if possession == "away" else 368
            (football if kind == "football" else baseball)(draw, x, 28 if kind == "football" else 28)
        if badge is not None:
            side = team_side(game, badge[1])
            if side is not None:
                hockey_stick(draw, 18 if side == "away" else 370, icon_y + 1)
        centered(draw, shorten_status(game.get("status")), fonts.font, 128, 128, 0, YELLOW)
        detail, color = self._pinned_detail(kind, active, situation, badge)
        centered(draw, detail, fonts.tiny, 96, 192, 11, color)
        if kind == "baseball" and active:
            self._diamond(draw, situation, round(192 + text_width(draw, detail, fonts.tiny) / 2 + 8))
        centered(draw, self._pinned_footer(kind, situation), fonts.micro, 96, 192, 22, STATUS_GREY)
        if kind == "football" and active and situation.get("isRedZone"):
            draw.rectangle((0, 0, PANEL_W - 1, PANEL_H - 1), outline=RED_ZONE, width=1)
        return image

    @staticmethod
    def _pinned_detail(kind: str, active: bool, situation: Mapping[str, Any],
                       badge: tuple[str, object] | None) -> tuple[str, tuple[int, int, int]]:
        if not active:
            return "", WHITE
        if kind == "football":
            return str(situation.get("downDistFull") or situation.get("downDist") or ""), DOWN_GREEN
        if kind == "baseball":
            return f"{situation.get('balls', 0)}-{situation.get('strikes', 0)}  {situation.get('outs', 0)} OUT", WHITE
        if badge is not None:
            if badge[0] == "EN":
                return "EMPTY NET", YELLOW
            return ("POWER PLAY" if badge[0] == "PP" else f"POWER PLAY {badge[0]}"), YELLOW
        return "", WHITE

    @staticmethod
    def _pinned_footer(kind: str, situation: Mapping[str, Any]) -> str:
        if kind == "baseball" and situation.get("batter_name"):
            batter = f"AB: {situation.get('batter_name')} {situation.get('batter_h', 0)}-{situation.get('batter_ab', 0)}"
            pitcher = f"P: {situation.get('pitcher_name')}" if situation.get("pitcher_name") else ""
            return f"{batter}   {pitcher}".strip().upper()
        return ""

    @staticmethod
    def _diamond(draw: ImageDraw.ImageDraw, situation: Mapping[str, Any], left: int) -> None:
        bases = ((left + 4, 12, situation.get("onSecond")), (left, 16, situation.get("onThird")),
                 (left + 8, 16, situation.get("onFirst")))
        for x, y, occupied in bases:
            draw.rectangle((x, y, x + 3, y + 3), fill=YELLOW if occupied else DIM_BASE)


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
