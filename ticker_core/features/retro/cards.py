"""Draw scrolling content as 96 pixel terminal cards.

Each card has an inverse video header row and three or two body rows.
The header shows the state. The body shows team sprites, names, and values.
"""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any

from PIL import Image, ImageDraw

from ticker_core.features.throwback.cards import hockey_badge, sport_kind, team_side
from ticker_core.features.throwback.drawing import mapping, records, shorten_status

from .glyphs import CELL_W, text_width
from .screen import (
    AMBER,
    BLACK,
    CARD_W,
    DIM,
    MID,
    PHOSPHOR,
    RED_CARD,
    ROW_H,
    Color,
    LogoSource,
    canvas,
    inverse_bar,
    paste_sprite,
    placeholder,
    right_text,
    scanlines,
    sprite,
    team_sprite,
    text,
)

TEAM_ROW_H = 12
_ORDINAL_DOWN = re.compile(r"(\d)(?:ST|ND|RD|TH)\s*&\s*")


def game_detail(kind: str, active: bool, situation: Mapping[str, Any]) -> tuple[str, bool]:
    """Return the short live detail of one game and if it is a warning."""
    if not active:
        return "", False
    if kind == "football":
        down = str(situation.get("downDist") or "").split(" at ")[0].upper()
        return _ORDINAL_DOWN.sub(r"\1&", down), bool(situation.get("isRedZone"))
    if kind == "baseball":
        return f"{situation.get('balls', 0)}-{situation.get('strikes', 0)} {situation.get('outs', 0)}OUT", False
    badge = hockey_badge(situation) if kind == "hockey" else None
    if badge is not None:
        return badge[0], True
    return "", False


def header(draw: ImageDraw.ImageDraw, width: int, left_text: object, right_value: object, fill: Color) -> None:
    """Draw one inverse header row with a left and a right text run."""
    inverse_bar(draw, 0, width - 1, 0, fill)
    right = str(right_value or "")
    room = width - 2 - (text_width(right) + CELL_W if right else 0)
    text(draw, 1, 0, left_text, BLACK, width=room)
    if right:
        right_text(draw, width - 2, 0, right, BLACK)


class RetroCards:
    """Render every scrolling content family as one terminal card."""

    def __init__(self, team_logos: LogoSource, logos: LogoSource) -> None:
        self._team_logos = team_logos
        self._logos = logos

    def scoreboard(self, game: Mapping[str, Any]) -> Image.Image:
        """Draw the state header and one row for each team."""
        if str(game.get("type") or "").lower() == "fan_duel_joke_ad":
            return self.advert(game)
        image, draw = canvas(CARD_W)
        kind = sport_kind(game)
        state = str(game.get("state") or "")
        active = state == "in"
        situation = mapping(game.get("situation"))
        detail, warning = game_detail(kind, active, situation)
        fill = AMBER if warning else PHOSPHOR if active else MID
        header(draw, CARD_W, shorten_status(game.get("status")), detail, fill)
        possession = team_side(game, situation.get("activeTeam")) if active and kind in {"football", "baseball"} else None
        badge = hockey_badge(situation) if active and kind == "hockey" else None
        if badge is not None:
            possession = team_side(game, badge[1])
        leader = _leader(game) if state == "post" else None
        cards = records(situation.get("red_cards")) if kind == "soccer" else ()
        for index, side in enumerate(("away", "home")):
            top = ROW_H + index * TEAM_ROW_H
            self.team_row(image, draw, game, side, top, CARD_W, possession == side, leader not in {None, side})
            count = sum(1 for card in cards if bool(card.get("is_home")) == (side == "home"))
            for mark in range(min(count, 3)):
                x = 42 + mark * 4
                draw.rectangle((x, top + 3, x + 2, top + 9), fill=RED_CARD)
        if kind == "baseball" and active:
            bases(draw, situation, 50, 12)
        return scanlines(image)

    def team_row(self, image: Image.Image, draw: ImageDraw.ImageDraw, game: Mapping[str, Any], side: str,
                 top: int, width: int, marked: bool, trailing: bool) -> None:
        """Draw one team sprite, name, score, and possession marker."""
        abbr = str(game.get(f"{side}_abbr") or "")
        if not paste_sprite(image, team_sprite(self._team_logos, game, side, 12, 1), (1, top)):
            placeholder(draw, 1, top, 12, abbr[:1])
        color = MID if trailing else PHOSPHOR
        text(draw, 16, top + 3, abbr, color, width=24)
        if str(game.get("state") or "") != "pre":
            right_text(draw, width - 9, top + 3, game.get(f"{side}_score", 0), color)
        if marked:
            text(draw, width - 6, top + 3, "◄", AMBER)

    def stock(self, item: Mapping[str, Any]) -> Image.Image:
        """Draw one quote: symbol header, logo sprite, price, and change."""
        image, draw = canvas(CARD_W)
        change = str(item.get("away_score") or "0.00%")
        falling = change.startswith("-")
        header(draw, CARD_W, item.get("home_abbr"), "▼" if falling else "▲", AMBER if falling else PHOSPHOR)
        logo = sprite(self._logos.get(str(item.get("home_logo") or "") or None, (24, 24)), 12)
        left = 28 if paste_sprite(image, logo, (1, ROW_H)) else 1
        price = str(item.get("home_score") or "0.00")
        text(draw, left, 11, price if price.startswith("$") else f"${price}", PHOSPHOR, width=CARD_W - left)
        text(draw, left, 23, change if falling else f"+{change.lstrip('+')}", AMBER if falling else PHOSPHOR,
             width=CARD_W - left)
        return scanlines(image)

    def golf(self, item: Mapping[str, Any]) -> Image.Image:
        """Draw the top three golfers under the event name."""
        payload = mapping(item.get("golf") or item.get("masters"))
        if payload.get("format") == "match_play":
            rows = tuple((str(index + 1), str(team.get("abbr") or ""), str(team.get("score") or "--"))
                         for index, team in enumerate(records(payload.get("teams"))[:3]))
        else:
            players = [player for player in records(payload.get("players"))
                       if str(player.get("pos") or "").upper() not in {"WD", "DQ"}][:3]
            rows = tuple((str(player.get("pos") or "-"), (str(player.get("name") or "").split() or [""])[-1],
                          _golf_score(player.get("total"))) for player in players)
        return self._leaderboard(str(payload.get("event_name") or item.get("away_abbr") or "PGA TOUR"), rows, PHOSPHOR)

    def racing(self, item: Mapping[str, Any]) -> Image.Image:
        """Draw the race name, flag state, and top three cars."""
        display = mapping(item.get("racing_display"))
        signals = records(display.get("signals"))
        flag = str(signals[0].get("code") or "") if signals else ""
        fill = PHOSPHOR if flag.lower() in {"", "green"} else AMBER
        rows = tuple((str(row.get("position") or index + 1), f"#{row.get('car', '')} {row.get('name', '')}",
                      str(row.get("compact_metric") or ""))
                     for index, row in enumerate(records(display.get("rows"))[:3]))
        return self._leaderboard(str(display.get("race_name") or item.get("status") or "RACE"), rows, fill)

    def leaderboard(self, item: Mapping[str, Any]) -> Image.Image:
        """Draw a provider leaderboard with its three leaders."""
        rows = tuple((str(index + 1), str(leader.get("name") or ""), str(leader.get("score") or ""))
                     for index, leader in enumerate(records(item.get("leaders"))[:3]))
        return self._leaderboard(str(item.get("tourney_name") or "LEADERS"), rows, PHOSPHOR)

    def _leaderboard(self, title: str, rows: tuple[tuple[str, str, str], ...], fill: Color) -> Image.Image:
        image, draw = canvas(CARD_W)
        header(draw, CARD_W, title, "", fill)
        for index, (position, name, value) in enumerate(rows):
            y = ROW_H * (index + 1)
            color = PHOSPHOR if index == 0 else MID
            text(draw, 1, y, position, DIM if index else MID, width=12)
            left = right_text(draw, CARD_W - 2, y, value, color)
            text(draw, 16, y, name, color, width=left - 16 - 2)
        return scanlines(image)

    def advert(self, item: Mapping[str, Any]) -> Image.Image:
        """Draw one hardware parody card as a two slot terminal message."""
        width = CARD_W + CARD_W // 2
        image, draw = canvas(width)
        header(draw, width, item.get("headline") or "FANDUEL", "AD", PHOSPHOR)
        logo = sprite(self._logos.get(str(item.get("logo") or "") or None, (24, 24)), 12)
        left = 28 if paste_sprite(image, logo, (1, ROW_H)) else 1
        text(draw, left, 10, item.get("tagline") or "", PHOSPHOR, width=width - left)
        text(draw, left, 22, f"> {item.get('detail') or 'PARODY'}", MID, width=width - left)
        return scanlines(image)


def bases(draw: ImageDraw.ImageDraw, situation: Mapping[str, Any], left: int, top: int) -> None:
    """Draw three base squares as a small diamond."""
    for x, y, occupied in ((left + 5, top, situation.get("onSecond")), (left, top + 5, situation.get("onThird")),
                           (left + 10, top + 5, situation.get("onFirst"))):
        if occupied:
            draw.rectangle((x, y, x + 3, y + 3), fill=AMBER)
        else:
            draw.rectangle((x, y, x + 3, y + 3), outline=DIM)


def _leader(game: Mapping[str, Any]) -> str | None:
    try:
        away, home = float(game.get("away_score") or 0), float(game.get("home_score") or 0)
    except (TypeError, ValueError):
        return None
    return None if away == home else "away" if away > home else "home"


def _golf_score(value: object) -> str:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        text_value = str(value or "").strip().upper()
        return "E" if text_value in {"E", "EVEN", "0"} else text_value or "--"
    return "E" if number == 0 else f"+{number}" if number > 0 else str(number)
