"""Coalesce concurrent reads and cache their completed responses."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Hashable
from threading import Event, Lock
from typing import Generic, TypeVar


K = TypeVar("K", bound=Hashable)
V = TypeVar("V")


class SingleFlightCache(Generic[K, V]):
    """Cache completed loader results and share one in-progress load per key."""

    def __init__(self, *, ttl: float, clock: Callable[[], float], max_entries: int = 512) -> None:
        if int(max_entries) < 1:
            raise ValueError("max_entries must be at least 1")
        self._ttl = float(ttl)
        self._clock = clock
        self._max_entries = int(max_entries)
        self._lock = Lock()
        self._values: OrderedDict[K, tuple[float, V]] = OrderedDict()
        self._inflight: dict[K, Event] = {}

    def get(self, key: K, loader: Callable[[], V]) -> V:
        """Return a fresh value or run one loader while matching callers wait."""
        while True:
            with self._lock:
                now = self._clock()
                cached = self._values.get(key)
                if cached is not None and 0 <= now - cached[0] < self._ttl:
                    self._values.move_to_end(key)
                    return cached[1]
                waiter = self._inflight.get(key)
                if waiter is None:
                    waiter = Event()
                    self._inflight[key] = waiter
                    break
            waiter.wait()

        try:
            value = loader()
            completed_at = self._clock()
        except BaseException:
            with self._lock:
                active = self._inflight.pop(key, None)
                if active is not None:
                    active.set()
            raise

        with self._lock:
            self._values[key] = (completed_at, value)
            self._values.move_to_end(key)
            if len(self._values) > self._max_entries:
                expired = [
                    cached_key
                    for cached_key, (stored_at, _) in self._values.items()
                    if not (0 <= completed_at - stored_at < self._ttl)
                ]
                for expired_key in expired:
                    self._values.pop(expired_key, None)
                while len(self._values) > self._max_entries:
                    self._values.popitem(last=False)
            active = self._inflight.pop(key, None)
            if active is not None:
                active.set()
        return value
