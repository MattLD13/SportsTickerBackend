"""Deterministic scheduling for provider-backed ticker snapshots."""

from __future__ import annotations

from sports_ticker.immutable import freeze as _freeze

import math
import hashlib
import inspect
import time
from inspect import Parameter, signature
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import Executor, Future
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from threading import Lock, RLock
from typing import Any, Protocol, TypeAlias

from .provider_recovery import ProviderRecovery

from sports_ticker.domain import DisplaySettings
from sports_ticker.providers import ProviderResult, normalize_settings


MonotonicClock: TypeAlias = Callable[[], float]
WallClock: TypeAlias = Callable[[], datetime]
ProviderDemandCallable: TypeAlias = Callable[
    [tuple[str, ...], Mapping[str, DisplaySettings], datetime],
    Mapping[str, frozenset[str]],
]
SettingsResolver: TypeAlias = Callable[
    [str], DisplaySettings | Mapping[str, object] | None
]
ProviderSettingsKey: TypeAlias = Callable[[DisplaySettings], object]
ProviderRefresh: TypeAlias = Callable[..., object]
SnapshotRefreshCallable: TypeAlias = Callable[
    [str, DisplaySettings, Mapping[str, object]], object
]


class SnapshotRefreshService(Protocol):
    """Port for one complete ticker snapshot transaction."""

    def refresh(
        self,
        ticker_id: str,
        settings: DisplaySettings,
        provider_data: Mapping[str, object],
    ) -> object:
        """Publish one complete snapshot from one immutable provider view."""


@dataclass(frozen=True, slots=True)
class SchedulerHealth:
    """Report one provider job's immutable scheduler health."""

    last_success: datetime | None = None
    last_error: str | None = None
    next_due: datetime | None = None
    consecutive_failures: int = 0
    refresh_calls: int = 0
    paused_refreshes: int = 0


@dataclass(frozen=True, slots=True)
class _ProviderJob:
    name: str
    interval: float
    refresh: ProviderRefresh
    settings_key: ProviderSettingsKey
    next_due: float
    refresh_changed: ProviderRefresh | None = None
    refresh_batch: Callable | None = None
    data_by_ticker: Mapping[str, "_CachedProviderData"] = field(
        default_factory=dict
    )
    health: SchedulerHealth = SchedulerHealth()


@dataclass(frozen=True, slots=True)
class _Ticker:
    ticker_id: str
    settings: SettingsResolver


@dataclass(frozen=True, slots=True)
class _CachedProviderData:
    """Keep one provider result with the exact settings that produced it."""

    settings_key: object
    value: object


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _all_settings_key(settings: DisplaySettings) -> DisplaySettings:
    """Keep the established full-settings cache behavior by default."""

    return settings


def _all_provider_demand(
    providers: tuple[str, ...],
    settings_by_ticker: Mapping[str, DisplaySettings],
    now: datetime,
) -> Mapping[str, frozenset[str]]:
    """Enable every registered ticker when the application sets no demand policy."""
    identifiers = frozenset(settings_by_ticker)
    return {name: identifiers for name in providers}




def _error_text(error: object) -> str:
    """Return stable text for one failed operation."""

    return str(error) or type(error).__name__


def _refresh_succeeded(result: object) -> tuple[bool, str | None]:
    """Read optional health fields from provider and snapshot results."""

    if result is False:
        return False, "refresh failed"
    if isinstance(result, ProviderResult):
        if result.health.healthy:
            return True, None
        return False, result.health.error or "provider unhealthy"

    success = getattr(result, "success", None)
    if success is False:
        error = getattr(result, "error", None)
        return False, str(error) if error else "refresh failed"
    return True, None


def _refresh_warning(result: object) -> str | None:
    """Read a nonblocking degraded-health message from an accepted provider result."""

    if isinstance(result, ProviderResult) and result.health.healthy:
        return result.health.error or None
    return None


def _format_ticker_messages(messages: list[tuple[str, str]]) -> str | None:
    """Collapse repeated provider messages before publishing scheduler health."""

    grouped: dict[str, list[str]] = {}
    for ticker_id, message in messages:
        grouped.setdefault(message, []).append(ticker_id)
    formatted: list[str] = []
    for message, ticker_ids in grouped.items():
        if len(ticker_ids) == 1:
            formatted.append(f"{ticker_ids[0]}: {message}")
        else:
            formatted.append(f"{len(ticker_ids)} tickers: {message}")
    return "; ".join(formatted) if formatted else None


class RefreshScheduler:
    """Schedule provider refreshes and publish complete ticker snapshots."""

    def __init__(
        self,
        refresh_service: SnapshotRefreshService | SnapshotRefreshCallable,
        *,
        monotonic: MonotonicClock = time.monotonic,
        wall_clock: WallClock = _utc_now,
        incidents=None,
        recovery: ProviderRecovery | None = None,
        executor: Executor | None = None,
    ) -> None:
        """Capture refresh and clock ports without starting background work."""

        self._incidents = incidents
        self.recovery = recovery or ProviderRecovery()
        self.active_provider = None
        self.last_progress_at = None
        self._refresh_service = refresh_service
        self._monotonic = monotonic
        self._wall_clock = wall_clock
        self._providers: dict[str, _ProviderJob] = {}
        self._tickers: dict[str, _Ticker] = {}
        self._provider_demand: ProviderDemandCallable = _all_provider_demand
        self._last_demand: dict[str, frozenset[str]] = {}
        self._executor = executor
        self._pending: dict[str, tuple[Future, dict[str, object]]] = {}
        self._requested: dict[str, set[str]] = {}
        self._request_lock = Lock()
        self._state_lock = RLock()
        self._wake: Callable[[], None] = lambda: None

    def set_wake(self, wake: Callable[[], None]) -> None:
        """Wake the runtime when source changes or provider results arrive."""
        self._wake = wake

    def request_refresh(self, name: str, topics: set[str]) -> None:
        """Coalesce source notifications until the next scheduler pass."""
        with self._request_lock:
            self._requested.setdefault(name, set()).update(topics)
        self._wake()

    def set_provider_demand(self, policy: ProviderDemandCallable) -> None:
        """Set the application policy that selects demand once per scheduler pass."""
        self._provider_demand = policy


    def register_provider(
        self,
        name: str,
        interval: float,
        refresh: ProviderRefresh,
        *,
        settings_key: ProviderSettingsKey | None = None,
        refresh_changed: ProviderRefresh | None = None,
        refresh_batch: Callable | None = None,
    ) -> None:
        """Register one named settings-aware provider refresh job."""

        provider_name = str(name).strip()
        if not provider_name:
            raise ValueError("provider name must not be empty")
        if interval <= 0:
            raise ValueError("provider interval must be positive")
        if not callable(refresh):
            raise TypeError("provider refresh must be callable")
        if settings_key is not None and not callable(settings_key):
            raise TypeError("settings_key must be callable")

        with self._state_lock:
            if provider_name in self._providers:
                raise ValueError(f"provider already registered: {provider_name}")
            now = self._monotonic()
            wall_now = self._wall_clock()
            self._providers[provider_name] = _ProviderJob(
                name=provider_name,
                interval=float(interval),
                refresh=refresh,
                settings_key=settings_key or _all_settings_key,
                next_due=now,
                refresh_changed=refresh_changed,
                refresh_batch=refresh_batch,
                health=SchedulerHealth(next_due=wall_now),
            )

    def register_ticker(self, ticker_id: str, settings: SettingsResolver) -> None:
        """Register one ticker and its effective-settings resolver."""

        identifier = str(ticker_id).strip()
        if not identifier:
            raise ValueError("ticker ID must not be empty")
        if not callable(settings):
            raise TypeError("ticker settings resolver must be callable")
        with self._state_lock:
            if identifier in self._tickers:
                raise ValueError(f"ticker already registered: {identifier}")
            self._tickers[identifier] = _Ticker(identifier, settings)

    def unregister_ticker(self, ticker_id: str) -> bool:
        """Remove one ticker and every provider result scoped to that ticker."""

        identifier = str(ticker_id).strip()
        with self._state_lock:
            if identifier not in self._tickers:
                return False
            del self._tickers[identifier]
            for name, job in self._providers.items():
                data_by_ticker = dict(job.data_by_ticker)
                data_by_ticker.pop(identifier, None)
                self._providers[name] = replace(job, data_by_ticker=data_by_ticker)
            self._last_demand = {
                name: frozenset(item for item in demand if item != identifier)
                for name, demand in self._last_demand.items()
            }
        self.recovery.remove_ticker(identifier)
        return True

    def has_ticker(self, ticker_id: str) -> bool:
        """Return whether the scheduler has one ticker registration."""

        identifier = str(ticker_id).strip()
        with self._state_lock:
            return identifier in self._tickers

    @property
    def health(self) -> Mapping[str, SchedulerHealth]:
        """Return an immutable health snapshot keyed by provider name."""

        with self._state_lock:
            return MappingProxyType(
                {name: job.health for name, job in self._providers.items()}
            )

    def recovery_health(self) -> dict:
        """Expose circuit state using the scheduler's own monotonic clock."""
        return self.recovery.snapshot(self._monotonic())

    def get_health(self, name: str) -> SchedulerHealth:
        """Return immutable health for one registered provider."""

        provider_name = str(name).strip()
        with self._state_lock:
            try:
                return self._providers[provider_name].health
            except KeyError as error:
                raise KeyError(f"unknown provider: {name}") from error

    def run_due(self, now: float | None = None) -> tuple[str, ...]:
        """Run due jobs once and return ticker IDs published in this pass."""

        current = self._monotonic() if now is None else float(now)
        completed = {}
        for name, (future, keys) in tuple(self._pending.items()):
            if future.done():
                completed[name] = (future.result(), keys)
                del self._pending[name]
        with self._request_lock:
            requested = {name: topics for name, topics in self._requested.items()
                         if name not in self._pending and name not in completed}
            for name in requested:
                del self._requested[name]
        self.last_progress_at = self._monotonic()
        with self._state_lock:
            tickers_snapshot = tuple(self._tickers.values())
            providers_snapshot = dict(self._providers)
            last_demand = dict(self._last_demand)
        settings_by_ticker: dict[str, DisplaySettings] = {}
        settings_failures: set[str] = set()
        for ticker in tickers_snapshot:
            try:
                settings_by_ticker[ticker.ticker_id] = normalize_settings(
                    ticker.settings(ticker.ticker_id)
                )
            except Exception:
                settings_failures.add(ticker.ticker_id)

        settings_key_cache: dict[tuple[str, str], object] = {}

        def settings_key_for(
            job: _ProviderJob,
            ticker_id: str,
            settings: DisplaySettings,
        ) -> object:
            """Freeze one provider key once for this scheduler pass."""

            cache_key = (job.name, ticker_id)
            if cache_key not in settings_key_cache:
                settings_key_cache[cache_key] = _freeze(job.settings_key(settings))
            return settings_key_cache[cache_key]

        wall_now = self._wall_clock()
        active_by_name = self._provider_demand(tuple(providers_snapshot), settings_by_ticker, wall_now)
        due_by_name = {
            job.name: job
            for job in providers_snapshot.values()
            if current >= job.next_due
            and job.name not in self._pending
        }
        for job in providers_snapshot.values():
            if job.name in self._pending:
                continue
            if job.name in requested or job.name in completed:
                due_by_name[job.name] = job
            if active_by_name[job.name] - last_demand.get(job.name, frozenset()):
                due_by_name[job.name] = job
            for ticker_id, settings in settings_by_ticker.items():
                if ticker_id not in active_by_name[job.name]:
                    continue
                cached = job.data_by_ticker.get(ticker_id)
                if cached is None and job.health.last_success is not None:
                    due_by_name[job.name] = job
                elif cached is not None and cached.settings_key != settings_key_for(job, ticker_id, settings):
                    due_by_name[job.name] = job
        with self._state_lock:
            self._last_demand = dict(active_by_name)
        due = tuple(due_by_name.values())
        if not due:
            return ()

        wall_now = self._wall_clock()
        publish_targets: set[str] = set()

        for job in due:
            topics = requested.get(job.name)
            changed_only = bool(topics) and current < job.next_due
            advanced = job.next_due if job.name in completed or changed_only else _advance_due(job.next_due, current, job.interval)
            wall_due = wall_now + timedelta(seconds=advanced - current)
            updated = replace(
                job,
                next_due=advanced,
                health=replace(job.health, next_due=wall_due),
            )
            selected = {
                ticker_id: settings for ticker_id, settings in settings_by_ticker.items()
                if ticker_id in active_by_name[job.name]
                and (not changed_only or any(settings.active_sports.get(topic, True) for topic in topics))
            }
            if self._executor is not None and job.name not in completed:
                keys = {ticker_id: settings_key_for(job, ticker_id, settings) for ticker_id, settings in selected.items()
                        if self.recovery.permitted(job.name, ticker_id, settings_key_for(job, ticker_id, settings), current)}
                selected = {ticker_id: selected[ticker_id] for ticker_id in keys}
                if not selected:
                    with self._state_lock:
                        self._providers[job.name] = replace(
                            updated,
                            data_by_ticker={
                                tid: val for tid, val in updated.data_by_ticker.items() if tid in self._tickers
                            },
                        )
                    continue
                refresh = job.refresh_changed if changed_only and job.refresh_changed is not None else job.refresh
                future = self._executor.submit(_read_provider_batch, refresh, selected,
                                               batch=job.refresh_batch, live_only=changed_only)
                self._pending[job.name] = (future, keys)
                with self._state_lock:
                    self._providers[job.name] = replace(
                        updated,
                        data_by_ticker={
                            tid: val for tid, val in updated.data_by_ticker.items() if tid in self._tickers
                        },
                    )
                future.add_done_callback(lambda done: self._wake())
                continue
            data_by_ticker = dict(job.data_by_ticker)
            errors: list[tuple[str, str]] = []
            warnings: list[tuple[str, str]] = []
            success_count = 0
            attempted = skipped = 0
            for ticker_id, settings in settings_by_ticker.items():
                if ticker_id not in selected:
                    skipped += 1
                    continue
                key = settings_key_for(job, ticker_id, settings)
                if job.name in completed:
                    results, keys = completed[job.name]
                    if ticker_id not in keys:
                        continue
                    if keys[ticker_id] != key:
                        self.request_refresh(job.name, set())
                        continue
                if not self.recovery.permitted(job.name, ticker_id, key, current):
                    skipped += 1
                    continue
                attempted += 1
                publish_targets.add(ticker_id)
                result = None
                self.active_provider = job.name
                self.last_progress_at = self._monotonic()
                try:
                    if job.name in completed:
                        result = results[ticker_id]
                        if isinstance(result, Exception):
                            raise result
                    else:
                        refresh = job.refresh_changed if changed_only and job.refresh_changed is not None else job.refresh
                        result = _run_provider_refresh(refresh, ticker_id, settings)
                    ok, error = _refresh_succeeded(result)
                    if not ok:
                        raise RuntimeError(error or "provider refresh failed")
                    warning = _refresh_warning(result)
                except Exception as error:
                    message = _error_text(error)
                    errors.append((ticker_id, message))
                    retry_at = self.recovery.failed(job.name, ticker_id, key, current)
                    if self._incidents is not None:
                        diagnostic = getattr(getattr(result, "health", None), "diagnostic", None)
                        self._incidents.record("provider_failure", component=job.name, error=error, context={
                            "ticker_id": ticker_id, "settings_fingerprint": hashlib.sha256(repr(key).encode()).hexdigest(),
                            "entrypoint": getattr(job.refresh, "__module__", "") + "." + getattr(job.refresh, "__qualname__", ""),
                            "source_file": inspect.getsourcefile(job.refresh) if inspect.isfunction(job.refresh) or inspect.ismethod(job.refresh) else None,
                            "retry_in_seconds": max(0, retry_at - current), "source_failure": dict(diagnostic) if diagnostic else None,
                        })
                else:
                    recovered = self.recovery.succeeded(job.name, ticker_id, key)
                    if recovered and self._incidents is not None:
                        self._incidents.record("provider_recovered", component=job.name, context={"ticker_id": ticker_id})
                    if warning:
                        warnings.append((ticker_id, warning))
                        if self._incidents is not None:
                            self._incidents.record("provider_degraded", component=job.name, error=warning,
                                                   context={"ticker_id": ticker_id, "entrypoint": getattr(job.refresh, "__qualname__", "")})
                    data_by_ticker[ticker_id] = _CachedProviderData(
                        settings_key=settings_key_for(job, ticker_id, settings),
                        value=_freeze(result),
                    )
                    success_count += 1
                finally:
                    self.active_provider = None
                    self.last_progress_at = self._monotonic()

            if not attempted:
                health = replace(job.health, next_due=wall_due)
            elif errors:
                health = SchedulerHealth(
                    last_success=wall_now if success_count else job.health.last_success,
                    last_error=_format_ticker_messages(errors + warnings),
                    next_due=wall_due,
                    consecutive_failures=job.health.consecutive_failures + 1,
                )
            elif warnings:
                health = SchedulerHealth(
                    last_success=wall_now,
                    last_error=_format_ticker_messages(warnings),
                    next_due=wall_due,
                    consecutive_failures=0,
                )
            else:
                health = SchedulerHealth(
                    last_success=wall_now,
                    last_error=None,
                    next_due=wall_due,
                    consecutive_failures=0,
                )
            with self._state_lock:
                active_ids = set(self._tickers)
                filtered_data = {tid: val for tid, val in data_by_ticker.items() if tid in active_ids}
                self._providers[job.name] = replace(
                    updated,
                    data_by_ticker=filtered_data,
                    health=replace(health, refresh_calls=job.health.refresh_calls + attempted,
                                   paused_refreshes=job.health.paused_refreshes + skipped),
                )

        with self._state_lock:
            publish_tickers = tuple(self._tickers.values())
            providers_after = dict(self._providers)
        published: list[str] = []
        for ticker in publish_tickers:
            ticker_id = ticker.ticker_id
            if ticker_id not in publish_targets:
                continue
            settings = settings_by_ticker.get(ticker_id)
            if settings is None or ticker_id in settings_failures:
                continue

            provider_data: dict[str, object] = {}
            for name, job in providers_after.items():
                cached = job.data_by_ticker.get(ticker_id)
                if cached is None:
                    continue
                if cached.settings_key != settings_key_for(job, ticker_id, settings):
                    continue
                provider_data[name] = cached.value

            if not provider_data:
                continue

            try:
                self.last_progress_at = self._monotonic()
                result = _run_snapshot_refresh(
                    self._refresh_service,
                    ticker_id,
                    settings,
                    MappingProxyType(provider_data),
                )
                ok, error = _refresh_succeeded(result)
                if not ok:
                    raise RuntimeError(error or "snapshot refresh failed")
            except Exception as error:
                failed_providers = tuple(provider_data) if provider_data else tuple(job.name for job in due)
                self._record_refresh_failure(failed_providers, error)
            else:
                published.append(ticker_id)

        return tuple(published)

    def _record_refresh_failure(
        self,
        targets: Iterable[str],
        error: Exception,
    ) -> None:
        """Record a full-snapshot failure against affected provider jobs."""

        message = _error_text(error)
        with self._state_lock:
            for name in targets:
                current = self._providers.get(name)
                if current is None:
                    continue
                self._providers[name] = replace(
                    current,
                    health=replace(
                        current.health,
                        last_error=message,
                        consecutive_failures=current.health.consecutive_failures + 1,
                    ),
                )

    def close(self) -> None:
        """Close the refresh service and its owned providers."""

        if self._executor is not None:
            self._executor.shutdown(wait=True, cancel_futures=True)
        close = getattr(self._refresh_service, "close", None)
        if callable(close):
            close()


def _read_provider_batch(refresh: ProviderRefresh, settings_by_ticker: Mapping[str, DisplaySettings], *,
                         batch: Callable | None = None, live_only: bool = False) -> dict[str, object]:
    """Read one provider batch outside the scheduler state owner."""
    if batch is not None:
        try:
            result = batch(settings_by_ticker, live_only=live_only)
            if not isinstance(result, Mapping) or set(result) != set(settings_by_ticker):
                raise ValueError("provider batch returned the wrong ticker identifiers")
            return dict(result)
        except Exception as error:
            return {ticker_id: error for ticker_id in settings_by_ticker}
    results = {}
    for ticker_id, settings in settings_by_ticker.items():
        try:
            results[ticker_id] = _run_provider_refresh(refresh, ticker_id, settings)
        except Exception as error:
            results[ticker_id] = error
    return results


def _advance_due(next_due: float, now: float, interval: float) -> float:
    """Advance a due time beyond the current monotonic reading."""

    if next_due > now:
        return next_due
    steps = math.floor((now - next_due) / interval) + 1
    return next_due + steps * interval


def _run_snapshot_refresh(
    service: SnapshotRefreshService | SnapshotRefreshCallable,
    ticker_id: str,
    settings: DisplaySettings,
    provider_data: Mapping[str, object],
) -> object:
    """Run either a callable port or an object with a refresh method."""

    if callable(service):
        return service(ticker_id, settings, provider_data)
    return service.refresh(ticker_id, settings, provider_data)


def _run_provider_refresh(
    refresh: ProviderRefresh,
    ticker_id: str,
    settings: DisplaySettings,
) -> object:
    """Call a ticker-scoped provider when its declared signature accepts one."""

    try:
        parameters = tuple(signature(refresh).parameters.values())
    except (TypeError, ValueError):
        return refresh(settings)
    positional = tuple(
        value
        for value in parameters
        if value.kind in (Parameter.POSITIONAL_ONLY, Parameter.POSITIONAL_OR_KEYWORD)
    )
    has_variadic = any(value.kind is Parameter.VAR_POSITIONAL for value in parameters)
    if has_variadic or len(positional) >= 2:
        return refresh(ticker_id, settings)
    return refresh(settings)


__all__ = [
    "MonotonicClock",
    "ProviderRefresh",
    "ProviderSettingsKey",
    "RefreshScheduler",
    "SchedulerHealth",
    "SnapshotRefreshCallable",
    "SettingsResolver",
    "SnapshotRefreshService",
    "WallClock",
]
