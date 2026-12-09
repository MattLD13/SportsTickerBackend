"""Immutable models for canonical ticker content and display settings."""

from __future__ import annotations

from sports_ticker.immutable import freeze as _freeze

from collections.abc import Mapping
from dataclasses import dataclass, field
import math
from types import MappingProxyType
from typing import Any
import re

from sports_ticker.leagues import allows_my_team_selection, college_conference_settings
CONTENT_FAMILIES: tuple[str, ...] = (
    "sports",
    "weather",
    "music",
    "flights",
    "airports",
    "golf",
    "racing",
    "clock",
    "status",
    "stock",
)

DISPLAY_MODES: tuple[str, ...] = (
    "sports",
    "weather",
    "music",
    "flights",
    "airports",
    "stock",
    "clock",
)

SPORTS_PRESENTATIONS: tuple[str, ...] = ("rotation", "pinned")
SPORTS_FILTERS: tuple[str, ...] = ("all", "live", "my_teams")
DISPLAY_STYLES: tuple[str, ...] = ("modern", "throwback", "retro")
# A live delay of exactly one of these values selects its display style.
STYLE_LIVE_DELAY_SECONDS: Mapping[float, str] = MappingProxyType({15.0: "throwback", 30.0: "retro"})




@dataclass(frozen=True, slots=True)
class ContentItem:
    """Represent one canonical item from any ticker display family."""

    id: str = ""
    family: str = "sports"
    kind: str = "scoreboard"
    is_shown: bool = True
    data: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Normalize canonical text and freeze family-specific source facts."""

        family = str(self.family).strip().lower() or "sports"
        kind = str(self.kind).strip().lower() or "item"
        identifier = str(self.id).strip() or f"{family}:{kind}"
        if not isinstance(self.data, Mapping):
            raise TypeError("content data must be a mapping")
        frozen_data = _freeze(self.data)
        if not isinstance(frozen_data, Mapping):
            raise TypeError("content data must produce a mapping")
        object.__setattr__(self, "id", identifier)
        object.__setattr__(self, "family", family)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "is_shown", bool(self.is_shown))
        object.__setattr__(self, "data", frozen_data)


@dataclass(frozen=True, slots=True)
class DisplaySettings:
    """Represent the complete immutable settings needed by ticker modes."""

    active_sports: Mapping[str, bool] = field(default_factory=dict)
    my_teams: tuple[str, ...] = ()
    mode: str = "sports"
    sports_filter: str = "all"
    sports_presentation: str = "rotation"
    pinned_content_id: str = ""
    brightness: float = 100.0
    inverted: bool = False
    timezone: str = ""
    weather_city: str = "New York"
    weather_lat: float = 40.7128
    weather_lon: float = -74.0060
    airport_code_iata: str = "EWR"
    airport_code_icao: str = "KEWR"
    airport_name: str = "Newark Liberty International"
    track_flight_id: str = ""
    track_guest_name: str = ""
    live_delay_mode: bool = False
    live_delay_seconds: float = 45.0
    scroll_seamless: bool = True
    scroll_speed: float = 0.03
    score_alerts: bool = True
    active_conferences: Mapping[str, bool] = field(default_factory=dict)
    custom_stock_symbols: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Copy mutable input and normalize scalar settings."""

        symbols = self.custom_stock_symbols
        if not isinstance(symbols, (list, tuple)) or not all(isinstance(symbol, str) for symbol in symbols):
            raise ValueError("custom_stock_symbols must be an array of stock symbols")
        symbols = tuple(dict.fromkeys(symbol.strip().upper() for symbol in symbols))
        if len(symbols) > 30 or any(re.fullmatch(r"[A-Z][A-Z0-9]{0,9}(?:[.-][A-Z0-9]{1,3})?", symbol) is None for symbol in symbols):
            raise ValueError("custom_stock_symbols must contain up to 30 valid stock symbols")
        object.__setattr__(self, "custom_stock_symbols", symbols)

        active_sports = self.active_sports if hasattr(self.active_sports, "items") else {}
        normalized = {
            str(sport).strip().lower(): bool(enabled)
            for sport, enabled in active_sports.items()
        }
        active_conferences = self.active_conferences if hasattr(self.active_conferences, "items") else {}
        conference_normalized = {
            str(conference).strip().lower(): bool(enabled)
            for conference, enabled in active_conferences.items()
            if str(conference).strip()
        }
        # The unchanged controller sends conference toggles through active_sports.
        # Keep both settings views aligned for every backend consumer.
        conference_normalized.update(college_conference_settings(normalized))
        normalized.update(conference_normalized)
        object.__setattr__(self, "active_sports", MappingProxyType(normalized))
        object.__setattr__(self, "active_conferences", MappingProxyType(conference_normalized))
        teams = self.my_teams if isinstance(self.my_teams, (list, tuple, set, frozenset)) else ()
        object.__setattr__(
            self,
            "my_teams",
            tuple(
                dict.fromkeys(
                    identifier
                    for team in teams
                    for identifier in (str(team).strip(),)
                    if allows_my_team_selection(identifier)
                )
            ),
        )
        mode = str(self.mode).strip().lower() or "sports"
        if mode not in DISPLAY_MODES:
            choices = ", ".join(DISPLAY_MODES)
            raise ValueError(f"mode must be one of: {choices}")
        sports_filter = str(self.sports_filter).strip().lower() or "all"
        if sports_filter not in SPORTS_FILTERS:
            choices = ", ".join(SPORTS_FILTERS)
            raise ValueError(f"sports_filter must be one of: {choices}")
        sports_presentation = str(self.sports_presentation).strip().lower() or "rotation"
        if sports_presentation not in SPORTS_PRESENTATIONS:
            choices = ", ".join(SPORTS_PRESENTATIONS)
            raise ValueError(f"sports_presentation must be one of: {choices}")
        pinned_content_id = "" if self.pinned_content_id is None else str(self.pinned_content_id).strip()
        if sports_presentation == "pinned" and mode != "sports":
            raise ValueError("pinned sports presentation requires mode sports")
        if sports_presentation == "pinned" and not pinned_content_id:
            raise ValueError("pinned sports presentation requires pinned_content_id")
        if mode != "sports" and pinned_content_id:
            raise ValueError("pinned_content_id requires mode sports")
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "sports_filter", sports_filter)
        object.__setattr__(self, "sports_presentation", sports_presentation)
        object.__setattr__(self, "pinned_content_id", pinned_content_id)
        object.__setattr__(self, "brightness", _finite_float(self.brightness, "brightness", minimum=0.0, maximum=100.0))
        object.__setattr__(self, "inverted", bool(self.inverted))
        object.__setattr__(self, "timezone", str(self.timezone).strip())
        object.__setattr__(self, "weather_city", str(self.weather_city).strip())
        object.__setattr__(self, "weather_lat", _finite_float(self.weather_lat, "weather_lat", minimum=-90.0, maximum=90.0))
        object.__setattr__(self, "weather_lon", _finite_float(self.weather_lon, "weather_lon", minimum=-180.0, maximum=180.0))
        object.__setattr__(self, "airport_code_iata", str(self.airport_code_iata).strip().upper())
        object.__setattr__(self, "airport_code_icao", str(self.airport_code_icao).strip().upper())
        object.__setattr__(self, "airport_name", str(self.airport_name).strip())
        object.__setattr__(self, "track_flight_id", str(self.track_flight_id).strip())
        object.__setattr__(self, "track_guest_name", str(self.track_guest_name).strip())
        object.__setattr__(self, "live_delay_mode", bool(self.live_delay_mode))
        object.__setattr__(
            self,
            "live_delay_seconds",
            _finite_float(self.live_delay_seconds, "live_delay_seconds", minimum=0.0, maximum=180.0),
        )
        object.__setattr__(self, "scroll_seamless", bool(self.scroll_seamless))
        object.__setattr__(
            self,
            "scroll_speed",
            _finite_float(self.scroll_speed, "scroll_speed", maximum=10.0, strictly_positive=True),
        )
        object.__setattr__(self, "score_alerts", bool(self.score_alerts))

    @property
    def display_style(self) -> str:
        """Return the derived display style that every display client must use."""

        if not self.live_delay_mode:
            return "modern"
        return STYLE_LIVE_DELAY_SECONDS.get(self.live_delay_seconds, "modern")


def _finite_float(
    value: Any,
    name: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    strictly_positive: bool = False,
) -> float:
    """Validate one numeric setting as finite and within allowed bounds."""

    if isinstance(value, bool):
        raise TypeError(f"{name} must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    if strictly_positive and result <= 0.0:
        raise ValueError(f"{name} must be greater than zero")
    if minimum is not None and result < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    if maximum is not None and result > maximum:
        raise ValueError(f"{name} must be at most {maximum}")
    return result

__all__ = [
    "CONTENT_FAMILIES",
    "DISPLAY_MODES",
    "ContentItem",
    "DisplaySettings",
    "SPORTS_PRESENTATIONS",
    "SPORTS_FILTERS",
]
