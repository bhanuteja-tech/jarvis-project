"""Distributed sliding-window rate limiter with bounded in-memory fallback.

Uses Redis when available (atomic counter + TTL per bucket) and fails open to
a bounded process-local sliding-window store during local dev or Redis outages
so rate-limiting infrastructure never takes down the API.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict, deque
from threading import Lock
from typing import Any

logger = logging.getLogger(__name__)


class RateLimiter:
    """Thread-safe fixed/sliding-window rate limiter."""

    def __init__(
        self,
        redis_client: Any | None = None,
        *,
        max_buckets: int = 50_000,
    ) -> None:
        self._redis = redis_client
        self._max_buckets = max(1, int(max_buckets))
        self._lock = Lock()
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()

    def check(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int = 60,
    ) -> tuple[bool, int, int]:
        """Return ``(allowed, remaining, retry_after_seconds)``."""
        limit = max(1, int(limit))
        window_seconds = max(1, int(window_seconds))

        if self._redis is not None:
            try:
                bucket = f"jarvis:rl:{key}:{int(time.time()) // window_seconds}"
                count = int(self._redis.incr(bucket))
                if count == 1:
                    self._redis.expire(bucket, window_seconds + 1)
                remaining = max(0, limit - count)
                if count > limit:
                    retry_after = max(1, window_seconds - (int(time.time()) % window_seconds))
                    return False, 0, retry_after
                return True, remaining, 0
            except Exception as exc:  # noqa: BLE001 - fail open to memory
                logger.warning("Redis rate limiter error (%s); using memory fallback", type(exc).__name__)

        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            dq = self._buckets.get(key)
            if dq is None:
                while len(self._buckets) >= self._max_buckets:
                    self._buckets.popitem(last=False)
                dq = deque()
                self._buckets[key] = dq
            else:
                self._buckets.move_to_end(key)

            while dq and dq[0] <= cutoff:
                dq.popleft()

            if len(dq) >= limit:
                retry_after = max(1, int(window_seconds - (now - dq[0])) + 1)
                return False, 0, retry_after

            dq.append(now)
            return True, max(0, limit - len(dq)), 0

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()


__all__ = ["RateLimiter"]
