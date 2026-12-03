"""Settings-scoped immutable provider result cache."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import fields
import threading
from typing import Any

from sports_ticker.domain import DisplaySettings

from .contracts import ProviderHealth, ProviderResult


_SETTINGS_FIELDS = tuple(item.name for item in fields(DisplaySettings))


def _settings_cache_key(settings: DisplaySettings) -> tuple[object, ...]:
    """Return a hashable canonical key matching DisplaySettings equality."""

    return tuple(
        tuple(sorted(value.items())) if isinstance(value, Mapping) else value
        for value in (getattr(settings, name) for name in _SETTINGS_FIELDS)
    )


class SettingsResultCache:
    """Keep a bounded LRU cache of healthy results for each settings and owner scope."""

    def __init__(self, *, max_entries: int = 256) -> None:
        if int(max_entries) < 1:
            raise ValueError("max_entries must be at least 1")
        self._max_entries = int(max_entries)
        self._entries: OrderedDict[tuple[str, tuple[object, ...]], tuple[DisplaySettings, ProviderResult]] = OrderedDict()
        self._lock = threading.RLock()

    def get(self, settings: DisplaySettings, *, scope: str = "") -> ProviderResult | None:
        """Return the result produced for this owner and exact settings."""

        cache_key = (scope, _settings_cache_key(settings))
        with self._lock:
            entry = self._entries.get(cache_key)
            if entry is None:
                return None
            self._entries.move_to_end(cache_key)
            return entry[1]

    def set(self, settings: DisplaySettings, result: ProviderResult, *, scope: str = "") -> None:
        """Replace the result produced for this owner and exact settings."""

        cache_key = (scope, _settings_cache_key(settings))
        with self._lock:
            self._entries[cache_key] = (settings, result)
            self._entries.move_to_end(cache_key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def stale_result(
        self, settings: DisplaySettings, error: object, *, provider: str,
        scope: str = "", diagnostic: Mapping[str, Any] | None = None,
    ) -> ProviderResult:
        """Return matching retained content with an unhealthy provider status."""
        result = self.get(settings, scope=scope)
        health = ProviderHealth(False, provider, f"stale: {error}", diagnostic)
        if result is None:
            return ProviderResult(health=health)
        return ProviderResult(
            content=result.content, alerts=result.alerts, news=result.news,
            observed_at=result.observed_at, health=health,
        )


__all__ = ["SettingsResultCache"]
