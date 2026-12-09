"""Build the versioned JSON projection for ticker data."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime, time
import json
from pathlib import Path
from typing import Any

from backend_ops.incidents import redact

from ..domain import CONTENT_FAMILIES, ContentItem, DisplaySettings, TickerSnapshot
from ..markets import selected_market_groups
from ..providers.contracts import ProviderHealth
from ..providers.sports_display import matches_followed_team, project_sports_display
from .racing_display import racing_cards


_SPORTS_FAMILIES = frozenset(("sports", "golf", "racing"))
_EVENT_CARD_COLORS = {
    "f1": ("#E10600", "#3459A6"),
    "indycar": ("#006CB7", "#E54150"),
    "nascar": ("#2455A4", "#EAB83B"),
    "wec": ("#007EA8", "#7652B9"),
    "imsa": ("#D72638", "#1464A5"),
    "golf": ("#16875D", "#3F80A4"),
    "masters": ("#087345", "#D1A735"),
}
_MODE_FAMILIES = {
    "sports": _SPORTS_FAMILIES,
}
_LOGO_DECISIONS_PATH = Path(__file__).with_name("logo_rendering_decisions.json")
try:
    _LOGO_DECISION_EXPORT = json.loads(_LOGO_DECISIONS_PATH.read_text(encoding="utf-8"))
except (OSError, ValueError):
    _LOGO_DECISION_EXPORT = {}
_LOGO_RENDERING_TARGET_TICKER_ID = str(_LOGO_DECISION_EXPORT.get("target_ticker_id") or "").strip()
_LOGO_DECISIONS = {
    str(decision.get("team_key") or "").strip().lower(): decision
    for decision in _LOGO_DECISION_EXPORT.get("decisions", ())
    if isinstance(decision, Mapping) and decision.get("team_key")
}
_LOGO_DECISIONS_BY_URL = {
    str(decision.get("logo_url") or "").strip(): decision
    for decision in _LOGO_DECISIONS.values()
    if decision.get("logo_url")
}

def project_data_v2(
    snapshot: TickerSnapshot,
    health: ProviderHealth | Mapping[str, Any],
    meta: Mapping[str, Any],
) -> dict[str, Any]:
    """Return a new JSON-ready version two data projection."""

    if not isinstance(snapshot, TickerSnapshot):
        raise TypeError("snapshot must be a TickerSnapshot")
    if not isinstance(meta, Mapping):
        raise TypeError("meta must be a mapping")

    copied_meta = _json_value(meta)
    if not isinstance(copied_meta, dict):
        raise TypeError("meta must produce a mapping")

    content: dict[str, list[dict[str, Any]]] = {
        family: [] for family in CONTENT_FAMILIES
    }
    apply_logo_rendering = (
        bool(_LOGO_RENDERING_TARGET_TICKER_ID)
        and str(snapshot.ticker_id).strip() == _LOGO_RENDERING_TARGET_TICKER_ID
    )
    for order, item in enumerate(snapshot.content):
        family = item.family
        projected = _content_item(item, apply_logo_rendering=apply_logo_rendering)
        if family in {"sports", "racing"}:
            projected["rotation_order"] = order
        content.setdefault(family, []).append(projected)

    snapshot_value = {
        "ticker_id": str(snapshot.ticker_id), "revision": snapshot.revision,
        "observed_at": _json_value(snapshot.observed_at), "stale": _stale_value(meta),
    }
    timings = {item.id: _json_value(item.data["_source_timing"]) for item in snapshot.content
               if isinstance(item.data.get("_source_timing"), Mapping)}
    if timings or snapshot.committed_at_ms is not None:
        snapshot_value["timing"] = {
            "items": timings, "snapshot_ready_ms": snapshot.committed_at_ms,
        }
    return {
        "api_version": "v2",
        "snapshot": snapshot_value,
        "settings": _settings_value(snapshot.effective_settings),
        "content": content,
        "events": {
            "alerts": _overlay_items(snapshot.alerts, "score_alert"),
            "news": _overlay_items(snapshot.news, "news"),
        },
        "health": _health_value(health),
        "meta": copied_meta,
    }


def _settings_value(settings: DisplaySettings) -> dict[str, Any]:
    """Copy canonical display settings into a JSON-ready mapping."""

    if not isinstance(settings, DisplaySettings):
        raise TypeError("snapshot settings must be DisplaySettings")
    return {
        "active_sports": _json_value(settings.active_sports),
        "active_conferences": _json_value(settings.active_conferences),
        "my_teams": list(settings.my_teams),
        "custom_stock_symbols": list(settings.custom_stock_symbols),
        "mode": settings.mode,
        "sports_filter": settings.sports_filter,
        "sports_presentation": settings.sports_presentation,
        "pinned_content_id": settings.pinned_content_id,
        "brightness": settings.brightness,
        "inverted": settings.inverted,
        "timezone": settings.timezone,
        "weather_city": settings.weather_city,
        "weather_lat": settings.weather_lat,
        "weather_lon": settings.weather_lon,
        "airport_code_iata": settings.airport_code_iata,
        "airport_code_icao": settings.airport_code_icao,
        "airport_name": settings.airport_name,
        "track_flight_id": settings.track_flight_id,
        "track_guest_name": settings.track_guest_name,
        "live_delay_mode": settings.live_delay_mode,
        "live_delay_seconds": settings.live_delay_seconds,
        "display_style": settings.display_style,
        "scroll_seamless": settings.scroll_seamless,
        "scroll_speed": settings.scroll_speed,
        "score_alerts": settings.score_alerts,
    }


def select_display_content(
    content: Mapping[str, list[dict[str, Any]]],
    settings: Mapping[str, Any],
    allowed_modes: Iterable[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return capability-compatible mode content and mark eligible records."""

    mode = str(settings.get("mode") or "sports").strip().lower()
    supported = tuple(dict.fromkeys(str(item).strip().lower() for item in (allowed_modes or ()) if str(item).strip()))
    if mode != "pairing" and supported and mode not in supported:
        mode = supported[0]
        if isinstance(settings, dict):
            settings["mode"] = mode
    if mode == "pairing":
        return {}
    families = _MODE_FAMILIES.get(mode, frozenset((mode,)))
    selected = {
        family: list(items)
        for family, items in content.items()
        if family in families and items
    }
    if mode == "sports":
        selected = {
            family: [_sports_item(item, settings) for item in items]
            for family, items in selected.items()
        }
    elif mode == "stock":
        selected["stock"] = _market_items(selected.get("stock", ()), settings)
    return selected


def _sports_item(item: Mapping[str, Any], settings: Mapping[str, Any]) -> dict[str, Any]:
    """Mark one sports item for rotation, a sports filter, or pinning."""

    projected = dict(item)
    visible = bool(projected.get("is_shown", True))
    pinned = str(settings.get("pinned_content_id") or "").strip()
    if pinned:
        projected["is_shown"] = visible and str(projected.get("id") or "") == pinned
        return projected
    sports_filter = str(settings.get("sports_filter") or "all").strip().lower()
    if sports_filter == "live":
        state = str(_item_data(projected).get("state") or "").strip().lower()
        visible = visible and state in {"in", "half", "crit"}
    elif sports_filter == "my_teams":
        visible = visible and _is_my_team_game(projected, settings)
    projected["is_shown"] = visible
    return projected


def _market_items(
    items: list[dict[str, Any]], settings: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Return only the enabled market groups from the shared quote snapshot."""

    active = settings.get("active_sports")
    active_mapping = active if isinstance(active, Mapping) else {}
    enabled = {group.id for group in selected_market_groups(active_mapping)}
    selected = [
        item
        for item in items
        if str(_item_data(item).get("market_group") or "").strip().lower() in enabled
    ]
    custom = {
        str(_item_data(item).get("symbol")): item
        for item in selected
        if _item_data(item).get("market_group") == "stock_custom"
    }
    return [item for item in selected if _item_data(item).get("market_group") != "stock_custom"] + [
        custom[symbol] for symbol in settings.get("custom_stock_symbols", ()) if symbol in custom
    ]


def _is_my_team_game(item: Mapping[str, Any], settings: Mapping[str, Any]) -> bool:
    """Return if either game team belongs to the selected team list."""

    raw_teams = settings.get("my_teams", ())
    if not raw_teams:
        return False
    data = _item_data(item)
    sport = str(data.get("sport") or "").strip().lower()
    if not sport:
        return False
    for side in ("home_abbr", "away_abbr"):
        team_abbr = str(data.get(side) or "").strip()
        if team_abbr and matches_followed_team(sport, team_abbr, raw_teams):
            return True
    return False


def _item_data(item: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return an item data mapping without accepting an invalid payload."""

    data = item.get("data")
    return data if isinstance(data, Mapping) else {}


def _content_item(item: ContentItem, *, apply_logo_rendering: bool = False) -> dict[str, Any]:
    if not isinstance(item, ContentItem):
        raise TypeError("snapshot content must contain ContentItem values")
    data = dict(item.data)
    data.pop("_source_timing", None)
    if item.family in {"sports", "golf", "racing"}:
        data = project_sports_display(data)
    if item.family in {"golf", "racing"}:
        sport = str(data.get("sport") or item.kind).lower()
        golf = data.get("golf") if isinstance(data.get("golf"), Mapping) else {}
        if item.family == "golf" and str(golf.get("brand") or "").lower() == "masters":
            sport = "masters"
        colors = _EVENT_CARD_COLORS.get(sport)
        if colors:
            for side, color in zip(("away", "home"), colors):
                if not data.get(f"{side}_color"):
                    data[f"{side}_color"] = color
    if item.family == "racing":
        data["racing_display"] = {"cards": racing_cards(data)}
    if apply_logo_rendering and item.family == "sports":
        for side in ("home", "away"):
            rendering = _logo_rendering_choice(data, side)
            if rendering is not None:
                data[f"{side}_logo_rendering"] = rendering
    return {
        "id": item.id,
        "family": item.family,
        "kind": item.kind,
        "is_shown": item.is_shown,
        "data": _json_value(data),
    }


def _logo_rendering_choice(item: Mapping[str, Any], side: str) -> dict[str, Any] | None:
    """Return one saved logo method for a team in a projected sports item."""
    league = str(item.get("league_id") or item.get("sport") or "").strip().lower()
    abbreviation = str(item.get(f"{side}_abbr") or "").strip().upper()
    decision = _LOGO_DECISIONS.get(f"{league}:{abbreviation}".lower())
    if decision is None:
        logo_url = str(item.get(f"{side}_logo") or "").strip()
        decision = _LOGO_DECISIONS_BY_URL.get(logo_url)
    if decision is None:
        return None
    choice = str(decision.get("choice") or "").strip().lower()
    if choice not in {"old", "new"}:
        return None
    settings = decision.get(choice)
    if not isinstance(settings, Mapping):
        return None
    return {
        "method": choice,
        "outline": str(settings.get("outline") or "off"),
        "cutoff": int(settings.get("cutoff", 35)),
        "status": str(decision.get("status") or "saved_for_later"),
    }


def _overlay_items(items: tuple[object, ...], default_kind: str) -> list[dict[str, Any]]:
    """Project provider overlays with the event envelope required by every V2 client."""

    projected: list[dict[str, Any]] = []
    for item in items:
        value = _json_value(item)
        if not isinstance(value, Mapping):
            raise TypeError("snapshot overlays must contain mappings")
        record = dict(value)
        event_id = str(record.get("id") or "").strip()
        if not event_id:
            raise ValueError("snapshot overlays must contain an id")
        kind = str(record.get("kind") or default_kind).strip().lower() or default_kind
        projected.append({
            "event_id": event_id,
            "kind": kind,
            "payload": record,
        })
    return projected


def _health_value(health: ProviderHealth | Mapping[str, Any]) -> dict[str, Any]:
    """Copy provider health while keeping it separate from snapshot staleness."""

    if isinstance(health, ProviderHealth):
        error = redact(health.error) if isinstance(health.error, str) else health.error
        return {
            "provider": health.provider,
            "healthy": health.healthy,
            "error": error,
        }
    if not isinstance(health, Mapping):
        raise TypeError("health must be ProviderHealth or a mapping")
    raw_error = health.get("error")
    error = redact(raw_error) if isinstance(raw_error, str) else _json_value(raw_error)
    return {
        "provider": str(health.get("provider", "provider")),
        "healthy": bool(health.get("healthy", health.get("ok", False))),
        "error": error,
    }


def _stale_value(meta: Mapping[str, Any]) -> Any:
    """Copy the displayed stale state from explicit metadata."""

    return _json_value(meta.get("stale", False))


def _json_value(value: Any) -> Any:
    """Copy supported immutable values into JSON-compatible containers."""

    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_value(child) for key, child in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_value(child) for child in value]
    raise TypeError(f"value of type {type(value).__name__} is not JSON-ready")


__all__ = ["project_data_v2", "select_display_content"]
