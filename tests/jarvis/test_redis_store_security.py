"""Security regressions for the Redis-backed session store."""

from __future__ import annotations

import json

import pytest

from app.jarvis.redis_store import RedisSessionStore
from app.jarvis.sessions import DomainViolation


class FakeRedis:
    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = json.dumps(payload)

    def get(self, key: str) -> str:
        return self.payload

    def setex(self, key: str, ttl: int, value: str) -> None:
        self.payload = value


def _store(domain: str = "computer") -> RedisSessionStore:
    return RedisSessionStore(
        redis_client=FakeRedis(
            {
                "session_id": "shared-session",
                "user_id": "user-a",
                "domain": domain,
                "created_at": "2026-12-17T00:00:00+00:00",
            }
        )
    )


def test_redis_session_id_cannot_be_reused_by_another_user() -> None:
    store = _store()

    with pytest.raises(PermissionError):
        store.get_or_create(
            "shared-session", user_id="user-b", domain="computer", lock=True
        )


def test_redis_locked_session_cannot_be_reused_from_another_domain() -> None:
    store = _store()

    with pytest.raises(DomainViolation):
        store.get_or_create(
            "shared-session", user_id="user-a", domain="career", lock=True
        )


def test_redis_store_reuses_live_session_object_within_process() -> None:
    store = _store()

    first = store.get_or_create(
        "shared-session", user_id="user-a", domain="computer", lock=True
    )
    second = store.get_or_create(
        "shared-session", user_id="user-a", domain="computer", lock=True
    )

    assert second is first
