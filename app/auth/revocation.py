"""Atomic, durable refresh-token revocation store.

Supports:
- **PostgreSQL / SQLAlchemy (``RevokedTokenORM``)**: shared, durable across
  all workers, pods, and restarts; primary-key uniqueness makes ``claim_once``
  strictly atomic against concurrent refresh races.
- **Redis (optional fast path)**: ``SET key 1 EX ttl NX`` is atomic across
  workers/pods with automatic TTL expiry.
- **Bounded in-memory fallback**: used strictly for unit tests / single-process
  development when neither Redis nor a DB session is supplied.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DBSession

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

    def attach_redis(self, redis_client: Any | None) -> None:
        """Attach or replace the shared Redis client (called during app startup)."""
        self._redis = redis_client

    def _key(self, jti: str) -> str:
        return f"jarvis:revoked_jti:{jti}"

    def _prune_expired(self, now: float) -> None:
        expired = [jti for jti, exp in self._revoked.items() if exp <= now]
        for jti in expired:
            self._revoked.pop(jti, None)
        while len(self._revoked) > self._max_entries:
            self._revoked.popitem(last=False)

    def _db_claim(self, db: DBSession, jti: str, expires_at: datetime) -> bool:
        """Atomically insert ``jti`` into ``revoked_tokens``; False if already revoked."""
        from app.db.models import RevokedTokenORM

        # Use a savepoint so an IntegrityError doesn't abort caller's outer transaction.
        nested = db.begin_nested()
        try:
            db.add(RevokedTokenORM(jti=jti, expires_at=expires_at))
            db.flush()
            nested.commit()
            return True
        except IntegrityError:
            nested.rollback()
            return False

    def _db_is_revoked(self, db: DBSession, jti: str) -> bool:
        from app.db.models import RevokedTokenORM

        row = db.scalar(select(RevokedTokenORM.jti).where(RevokedTokenORM.jti == jti))
        return row is not None

    def _db_prune_expired(self, db: DBSession, now_dt: datetime) -> None:
        from app.db.models import RevokedTokenORM

        try:
            db.execute(delete(RevokedTokenORM).where(RevokedTokenORM.expires_at <= now_dt))
        except Exception as exc:  # noqa: BLE001 - best-effort housekeeping
            logger.debug("Prune revoked_tokens skipped: %s", type(exc).__name__)

    def claim_once(
        self,
        jti: str | None,
        *,
        ttl_seconds: int,
        db: DBSession | None = None,
    ) -> bool:
        """Atomically claim/revoke ``jti`` on first use.

        Returns ``True`` iff this caller was the FIRST to revoke ``jti``.
        Returns ``False`` if ``jti`` was already revoked (replay or concurrent race).
        """
        if not jti or ttl_seconds <= 0:
            return False

        now = time.time()
        expires_at = datetime.now(UTC) + timedelta(seconds=int(ttl_seconds))

        # 1. Shared DB primary-key claim (durable across workers, pods & restarts).
        if db is not None:
            self._db_prune_expired(db, datetime.now(UTC))
            if not self._db_claim(db, jti, expires_at):
                return False
            db.commit()

        # 2. Shared Redis atomic SET NX EX (distributed fast path).
        if self._redis is not None:
            try:
                claimed = self._redis.set(self._key(jti), "1", ex=int(ttl_seconds), nx=True)
                if db is None and not claimed:
                    return False
            except Exception as exc:  # noqa: BLE001
                logger.warning("Redis token claim failed: %s", type(exc).__name__)
                if db is None:
                    # Fall through to in-memory only when no durable DB claim occurred.
                    pass

        # 3. Process-local cache / fallback.
        with self._lock:
            existing = self._revoked.get(jti)
            if db is None and self._redis is None and existing is not None and existing > now:
                return False
            self._revoked[jti] = now + ttl_seconds
            self._revoked.move_to_end(jti)
            self._prune_expired(now)
        return True

    def revoke(
        self,
        jti: str | None,
        *,
        ttl_seconds: int,
        db: DBSession | None = None,
    ) -> None:
        """Idempotently revoke ``jti`` (used by logout)."""
        self.claim_once(jti, ttl_seconds=ttl_seconds, db=db)

    def is_revoked(self, jti: str | None, *, db: DBSession | None = None) -> bool:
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
                if self._redis.exists(self._key(jti)):
                    return True
            except Exception as exc:  # noqa: BLE001
                logger.warning("Redis revocation check failed: %s", type(exc).__name__)

        if db is not None:
            try:
                return self._db_is_revoked(db, jti)
            except Exception as exc:  # noqa: BLE001
                logger.warning("DB revocation check failed: %s", type(exc).__name__)
        return False

    def clear(self) -> None:
        with self._lock:
            self._revoked.clear()


revocation_store = TokenRevocationStore()

__all__ = ["TokenRevocationStore", "revocation_store"]
