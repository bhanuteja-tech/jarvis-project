"""Refresh token revocation store (Redis-backed with bounded memory fallback).

Prevents reuse of rotated or logged-out refresh tokens across workers when
Redis is available, and falls back gracefully to a bounded process-local store
with expiry cleanup during local development or Redis outages.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from threading import Lock
from typing import Any

logger = logging.getLogger(__name__)


class TokenRevocationStore:
    """Stores revoked JWT ``jti`` values until their natural expiration."""

    def __init__(
        self,
        redis_client: Any | None = None,
        *,
        max_entries: int = 50_000,
    ) -> None:
        self._redis = redis_client
        self._max_entries = max(1, int(max_entries))
        self._lock = Lock()
        self._revoked: OrderedDict[str, float] = OrderedDict()

    def _key(self, jti: str) -> str:
        return f"jarvis:revoked_jti:{jti}"

    def _prune_expired(self, now: float) -> None:
        expired = [jti for jti, exp in self._revoked.items() if exp <= now]
        for jti in expired:
            self._revoked.pop(jti, None)
        while len(self._revoked) > self._max_entries:
            self._revoked.popitem(last=False)

    def revoke(self, jti: str | None, *, ttl_seconds: int) -> None:
        if not jti or ttl_seconds <= 0:
            return
        now = time.time()
        exp = now + ttl_seconds
        with self._lock:
            self._revoked[jti] = exp
            self._revoked.move_to_end(jti)
            self._prune_expired(now)

        if self._redis is not None:
            try:
                self._redis.set(self._key(jti), "1", ex=int(ttl_seconds))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Redis token revocation failed: %s", type(exc).__name__)

    def is_revoked(self, jti: str | None) -> bool:
        if not jti:
            return False
        now = time.time()
        with self._lock:
            exp = self._revoked.get(jti)
            if exp is not None:
                if exp > now:
                    return True
                self._revoked.pop(jti, None)

        if self._redis is not None:
            try:
                return bool(self._redis.exists(self._key(jti)))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Redis revocation check failed: %s", type(exc).__name__)
        return False

    def clear(self) -> None:
        with self._lock:
            self._revoked.clear()


revocation_store = TokenRevocationStore()

__all__ = ["TokenRevocationStore", "revocation_store"]
