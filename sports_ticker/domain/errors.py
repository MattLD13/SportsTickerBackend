"""Define explicit domain exceptions for backend boundaries."""

from __future__ import annotations


class DomainError(Exception):
    """Represent one domain invariant or ownership failure."""


class ResourceNotFoundError(DomainError):
    """Represent one missing durable domain resource."""

    def __init__(self, resource: str, identifier: str) -> None:
        self.resource = str(resource).strip() or "resource"
        self.identifier = str(identifier).strip()
        super().__init__(f"{self.resource} not found: {self.identifier}")


class TickerNotFoundError(ResourceNotFoundError):
    """Represent one missing ticker identifier."""

    def __init__(self, ticker_id: str) -> None:
        super().__init__("ticker", ticker_id)


class ScheduleRuleNotFoundError(ResourceNotFoundError):
    """Represent one missing schedule block or condition."""

    def __init__(self, identifier: str, *, resource: str = "schedule rule") -> None:
        super().__init__(resource, identifier)


class EventNotFoundError(ResourceNotFoundError):
    """Represent one missing overlay event identifier."""

    def __init__(self, event_id: str) -> None:
        super().__init__("event", event_id)


class SpotifyAccountNotFoundError(ResourceNotFoundError):
    """Represent one missing Spotify account identifier."""

    def __init__(self, spotify_account_id: str) -> None:
        super().__init__("spotify account", spotify_account_id)


class GroupCredentialsError(DomainError):
    """Represent one rejected controller group credential check."""


__all__ = [
    "DomainError",
    "EventNotFoundError",
    "GroupCredentialsError",
    "ResourceNotFoundError",
    "ScheduleRuleNotFoundError",
    "SpotifyAccountNotFoundError",
    "TickerNotFoundError",
]
