"""Bounded in-memory sliding-window rate limiter for public API routes."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
import math
import threading
import time


class SlidingWindowRateLimiter:
    """Track per-client sliding-window request counts and failure lockouts."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 4096,
    ) -> None:
        self._clock = clock
        self._max_keys = max(1, int(max_keys))
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], deque[float]] = {}
        self._windows: dict[tuple[str, str], float] = {}

    def allow(self, scope: str, key: str, *, limit: int, window_seconds: float) -> tuple[bool, int]:
        """Record one attempt when under the limit, or return a Retry-After duration."""

        now = float(self._clock())
        bucket_key = (scope, key)
        with self._lock:
            self._prune_if_needed(now)
            bucket = self._buckets.setdefault(bucket_key, deque())
            self._windows[bucket_key] = window_seconds
            self._evict_expired(bucket, now, window_seconds)
            if len(bucket) >= limit:
                retry_after = max(1, math.ceil(window_seconds - (now - bucket[0])))
                return False, retry_after
            bucket.append(now)
            return True, 0

    def is_locked(
        self,
        scope: str,
        key: str,
        *,
        limit: int,
        window_seconds: float,
    ) -> tuple[bool, int]:
        """Return whether a failure bucket currently blocks new attempts."""

        now = float(self._clock())
        bucket_key = (scope, key)
        with self._lock:
            bucket = self._buckets.get(bucket_key)
            if not bucket:
                return False, 0
            self._evict_expired(bucket, now, window_seconds)
            if len(bucket) < limit:
                if not bucket:
                    self._buckets.pop(bucket_key, None)
                    self._windows.pop(bucket_key, None)
                return False, 0
            retry_after = max(1, math.ceil(window_seconds - (now - bucket[0])))
            return True, retry_after

    def record_failure(self, scope: str, key: str, *, window_seconds: float) -> None:
        """Record one failed attempt for lockout tracking."""

        now = float(self._clock())
        bucket_key = (scope, key)
        with self._lock:
            self._prune_if_needed(now)
            bucket = self._buckets.setdefault(bucket_key, deque())
            self._windows[bucket_key] = window_seconds
            self._evict_expired(bucket, now, window_seconds)
            bucket.append(now)

    def reset(self, scope: str, key: str) -> None:
        """Clear one failure bucket after a valid attempt succeeds."""

        bucket_key = (scope, key)
        with self._lock:
            self._buckets.pop(bucket_key, None)
            self._windows.pop(bucket_key, None)

    @staticmethod
    def _evict_expired(bucket: deque[float], now: float, window_seconds: float) -> None:
        cutoff = now - window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def _prune_if_needed(self, now: float) -> None:
        if len(self._buckets) < self._max_keys:
            return
        stale_keys = [
            bucket_key
            for bucket_key, bucket in self._buckets.items()
            if not self._has_live_entries(bucket, now, self._windows.get(bucket_key, 0.0))
        ]
        for bucket_key in stale_keys:
            self._buckets.pop(bucket_key, None)
            self._windows.pop(bucket_key, None)
        while len(self._buckets) >= self._max_keys:
            oldest_key = next(iter(self._buckets))
            self._buckets.pop(oldest_key, None)
            self._windows.pop(oldest_key, None)

    def _has_live_entries(self, bucket: deque[float], now: float, window_seconds: float) -> bool:
        self._evict_expired(bucket, now, window_seconds)
        return bool(bucket)


__all__ = ["SlidingWindowRateLimiter"]
