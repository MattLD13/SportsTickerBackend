"""Draw scrolling content as cards in the original 64 pixel game card style."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from PIL import Image, ImageDraw

from sports_ticker.providers.sports_display import racing_signal
from ticker_core.features.sports.logo_rendering import get_prepared_team_logo
from ticker_core.features.sports.logo_visibility import LogoOutlineMode, paste_team_logo

from .drawing import (
    ABBR_GREY,
    CARD_W,
    DIM_BASE,
    DOWN_GREEN,
    GAIN,
    LOSS,
    PANEL_H,
    RED_ZONE,
    STATUS_GREY,
    WHITE,
    YELLOW,
    ThrowbackFonts,
    baseball,
    centered,
    fit,
    football,
    hex_color,
    hockey_stick,
    mapping,
    paste_rgba,
    records,
    right_aligned,
    shorten_status,
    text_width,
)

PODIUM = ((255, 215, 0), (192, 192, 192), (205, 127, 50))
UNDER_PAR = (100, 210, 100)
OVER_PAR = (220, 80, 80)


class LogoSource(Protocol):
    """Return prepared logos without I/O."""

    def get(self, url: str | None, size: tuple[int, int], *args: Any) -> Image.Image | None:
        """Return one prepared RGBA logo."""


def sport_kind(game: Mapping[str, Any]) -> str:
    """Return the scoreboard drawing family of one explicit sport value."""
    sport = str(game.get("sport") or "").lower()
    if any(value in sport for value in ("football", "nfl", "ncf")):
        return "football"
    if any(value in sport for value in ("hockey", "nhl")):
        return "hockey"
    if any(value in sport for value in ("baseball", "mlb", "wbc")):
        return "baseball"
    if "soccer" in sport:
        return "soccer"
    return "other"


def team_side(game: Mapping[str, Any], value: object) -> str | None:
    """Resolve one explicit team reference to the away or home side."""
    team = str(value or "").strip().upper()
    if not team:
        return None
    if team in {"HOME", str(game.get("home_abbr") or "").upper(), str(game.get("home_id") or "").upper()}:
        return "home"
    if team in {"AWAY", str(game.get("away_abbr") or "").upper(), str(game.get("away_id") or "").upper()}:
        return "away"
    return None


def score_text(game: Mapping[str, Any]) -> str:
    """Return the original away-home score, or VS before the game."""
    if str(game.get("state") or "") == "pre":
        return "VS"
    return f"{game.get('away_score', 0)}-{game.get('home_score', 0)}"


def hockey_badge(situation: Mapping[str, Any]) -> tuple[str, object] | None:
    """Return the empty net or power play label and its team."""
    if situation.get("emptyNet"):
        return "EN", situation.get("emptyNetSide")
    if situation.get("powerPlay"):
        label = str(mapping(situation.get("manpower")).get("powerPlayLabel") or "PP").upper()
        return label, situation.get("powerPlayTeam")
    return None


class ThrowbackCards:
    """Render every scrolling content family as one original style card."""

    def __init__(self, fonts: ThrowbackFonts, team_logos: LogoSource, logos: LogoSource) -> None:
        self._fonts = fonts
        self._team_logos = team_logos
        self._logos = logos

    def scoreboard(self, game: Mapping[str, Any]) -> Image.Image:
        """Port the original single game card to the explicit V2 scoreboard facts."""
        if str(game.get("type") or "").lower() == "fan_duel_joke_ad":
            return self.advert(game)
        image = Image.new("RGBA", (CARD_W, PANEL_H), (0, 0, 0, 255))
        draw = ImageDraw.Draw(image)
        fonts = self._fonts
        kind = sport_kind(game)
        active = str(game.get("state") or "") == "in"
        situation = mapping(game.get("situation"))
        possession = team_side(game, situation.get("activeTeam")) if kind in {"football", "baseball"} else None
        badge = hockey_badge(situation) if kind == "hockey" and active else None
        red_cards = records(situation.get("red_cards")) if kind == "soccer" else ()
        away_score, home_score = str(game.get("away_score", 0)), str(game.get("home_score", 0))
        indicator = active and (possession is not None or badge is not None)
        wide = (kind == "football" and active) or len(away_score) >= 2 or len(home_score) >= 2 or indicator or bool(red_cards)
        size = 16 if wide else 24
        logo_y = 5 if wide else 0
        positions = {"away": (2 if wide else 0, logo_y), "home": (46 if wide else 40, logo_y)}

        score = score_text(game)
        score_y, status_y = (10 if wide else 12), 22
        if len(away_score) >= 3 or len(home_score) >= 3:
            # Three digit scores need the full card width, so the logos move to the top corners.
            logo_y, score_y, status_y = 0, 14, 23
            positions = {side: (x, 0) for side, (x, _) in positions.items()}
        for side, position in positions.items():
            self.team_logo(image, draw, game, side, position, size)
        centered(draw, score, fonts.font, 0, CARD_W, score_y, WHITE, stroke_width=1, stroke_fill=(0, 0, 0))
        centered(draw, shorten_status(game.get("status")), fonts.micro, 0, CARD_W, status_y, STATUS_GREY)

        icon_y = logo_y + size + 3
        if active:
            if kind == "football" and possession:
                football(draw, self._icon_x(positions, possession, size), icon_y)
            elif kind == "baseball" and possession:
                baseball(draw, self._icon_x(positions, possession, size), icon_y)
            if kind == "football":
                down = str(situation.get("downDist") or "").split(" at ")[0]
                if down:
                    centered(draw, down, fonts.micro, 0, CARD_W, -1, DOWN_GREEN)
            elif kind == "baseball":
                self._bases(draw, situation)
            elif badge is not None:
                label, owner = badge
                centered(draw, label, fonts.micro, 0, CARD_W, -1, YELLOW)
                side = team_side(game, owner)
                if side is not None:
                    hockey_stick(draw, self._icon_x(positions, side, size) + 2, icon_y + 5)
        for card in red_cards:
            side = "home" if card.get("is_home") else "away"
            x = positions[side][0] + size + 1 if side == "away" else positions[side][0] - 4
            count = sum(1 for entry in red_cards if bool(entry.get("is_home")) == (side == "home"))
            for index in range(min(count, 3)):
                draw.rectangle((x, logo_y + index * 5, x + 2, logo_y + index * 5 + 3), fill=RED_ZONE)
        if kind == "football" and active and situation.get("isRedZone"):
            draw.rectangle((0, 0, CARD_W - 1, PANEL_H - 1), outline=RED_ZONE, width=1)
        return image

    def team_logo(self, image: Image.Image, draw: ImageDraw.ImageDraw, game: Mapping[str, Any], side: str,
                   position: tuple[int, int], size: int) -> None:
        url = str(game.get(f"{side}_logo") or "") or None
        logo = get_prepared_team_logo(self._team_logos, url, (size, size), game.get(f"{side}_logo_rendering"))
        if logo is not None:
            paste_team_logo(image, logo, position, outline_mode=LogoOutlineMode.SCROLL)
            return
        draw.text(position, str(game.get(f"{side}_abbr") or "")[:3], font=self._fonts.micro, fill=ABBR_GREY)

    @staticmethod
    def _icon_x(positions: Mapping[str, tuple[int, int]], side: str, size: int) -> int:
        x = positions[side][0] + size // 2
        return x - 2 if side == "away" else x + 2

    @staticmethod
    def _bases(draw: ImageDraw.ImageDraw, situation: Mapping[str, Any]) -> None:
        """Draw the original three base squares and add the current outs."""
        bases = ((32, 2, situation.get("onSecond")), (29, 5, situation.get("onThird")), (35, 5, situation.get("onFirst")))
        for x, y, occupied in bases:
            draw.rectangle((x, y, x + 2, y + 2), fill=YELLOW if occupied else DIM_BASE)
        try:
            outs = int(situation.get("outs") or 0)
        except (TypeError, ValueError):
            outs = 0
        for index in range(3):
            x = 28 + index * 4
            draw.rectangle((x, 9, x + 1, 10), fill=RED_ZONE if index < outs else DIM_BASE)

    def stock(self, item: Mapping[str, Any]) -> Image.Image:
        """Draw one quote as a game card: logo, symbol, price, and change."""
        image = Image.new("RGBA", (CARD_W, PANEL_H), (0, 0, 0, 255))
        draw = ImageDraw.Draw(image)
        fonts = self._fonts
        symbol = str(item.get("home_abbr") or "").upper()
        change = str(item.get("away_score") or "0.00%")
        color = LOSS if change.startswith("-") else GAIN
        logo_left = paste_rgba(image, self._logos.get(str(item.get("home_logo") or "") or None, (16, 16)), (2, 2))
        left = 20 if logo_left else 0
        centered(draw, symbol, fonts.font, left, CARD_W - left, 1, WHITE)
        price = str(item.get("home_score") or "0.00")
        centered(draw, price if price.startswith("$") else f"${price}", fonts.tiny, 0, CARD_W, 12, WHITE)
        arrow = "▼" if change.startswith("-") else "▲"
        centered(draw, f"{arrow} {change.lstrip('+-')}", fonts.micro, 0, CARD_W, 22, color)
        return image

    def golf(self, item: Mapping[str, Any]) -> Image.Image:
        """Draw the top three golfers under the event name."""
        payload = mapping(item.get("golf") or item.get("masters"))
        if payload.get("format") == "match_play":
            rows = tuple(
                (str(index + 1), str(team.get("abbr") or "")[:4], str(team.get("score") or "--"), WHITE)
                for index, team in enumerate(records(payload.get("teams"))[:3])
            )
        else:
            players = [player for player in records(payload.get("players"))
                       if str(player.get("pos") or "").upper() not in {"WD", "DQ"}][:3]
            rows = tuple(
                (str(player.get("pos") or "-")[:3], (str(player.get("name") or "").split() or [""])[-1].upper(),
                 _golf_score(player.get("total")),
                 _golf_color(player.get("total")))
                for player in players
            )
        title = str(payload.get("event_name") or item.get("away_abbr") or "PGA TOUR")
        return self._leaderboard(title, rows, YELLOW)

    def racing(self, item: Mapping[str, Any]) -> Image.Image:
        """Draw the race name, flag state, and top three cars."""
        display = mapping(item.get("racing_display"))
        signals = records(display.get("signals"))
        accent = tuple(racing_signal(signals[0].get("code"), "")["color_rgb"]) if signals else STATUS_GREY
        rows = tuple(
            (str(row.get("position") or index + 1), f"#{row.get('car', '')} {row.get('name', '')}",
             str(row.get("compact_metric") or ""), WHITE)
            for index, row in enumerate(records(display.get("rows"))[:3])
        )
        return self._leaderboard(str(display.get("race_name") or item.get("status") or "RACE"), rows, accent)

    def leaderboard(self, item: Mapping[str, Any]) -> Image.Image:
        """Draw a provider leaderboard with its three leaders."""
        rows = tuple(
            (str(index + 1), str(leader.get("name") or "")[:6].upper(), str(leader.get("score") or ""), WHITE)
            for index, leader in enumerate(records(item.get("leaders"))[:3])
        )
        return self._leaderboard(str(item.get("tourney_name") or "LEADERS"), rows, YELLOW)

    def _leaderboard(self, title: str, rows: tuple[tuple[str, str, str, tuple[int, int, int]], ...],
                     accent: tuple[int, int, int]) -> Image.Image:
        image = Image.new("RGBA", (CARD_W, PANEL_H), (0, 0, 0, 255))
        draw = ImageDraw.Draw(image)
        micro = self._fonts.micro
        centered(draw, title.upper(), micro, 0, CARD_W, -1, accent)
        for index, (position, name, value, color) in enumerate(rows):
            y = 7 + index * 8
            draw.text((1, y), position, font=micro, fill=PODIUM[index])
            right_aligned(draw, value, micro, CARD_W - 1, y, color)
            room = CARD_W - 13 - text_width(draw, value, micro) - 2
            draw.text((12, y), fit(draw, name, micro, room), font=micro, fill=WHITE)
        return image

    def advert(self, item: Mapping[str, Any]) -> Image.Image:
        """Draw one hardware parody card across two original card slots."""
        width = CARD_W * 2
        image = Image.new("RGBA", (width, PANEL_H), (0, 0, 0, 255))
        draw = ImageDraw.Draw(image)
        accent = hex_color(item.get("accent"), (24, 210, 110))
        left = 26 if paste_rgba(image, self._logos.get(str(item.get("logo") or "") or None, (18, 18)), (3, 7)) else 2
        draw.text((left, 0), fit(draw, item.get("headline") or "FANDUEL", self._fonts.font, width - left), font=self._fonts.font, fill=WHITE)
        draw.text((left, 12), fit(draw, item.get("tagline") or "", self._fonts.micro, width - left), font=self._fonts.micro, fill=accent)
        draw.text((left, 21), fit(draw, item.get("detail") or "PARODY", self._fonts.micro, width - left), font=self._fonts.micro, fill=STATUS_GREY)
        return image


def _golf_score(value: object) -> str:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        text = str(value or "").strip().upper()
        return "E" if text in {"E", "EVEN", "0"} else text or "--"
    return "E" if number == 0 else f"+{number}" if number > 0 else str(number)


def _golf_color(value: object) -> tuple[int, int, int]:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return WHITE
    return UNDER_PAR if number < 0 else OVER_PAR if number > 0 else WHITE
