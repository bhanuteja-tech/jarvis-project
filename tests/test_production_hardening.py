"""Regression tests for P0 production hardening fixes."""

from __future__ import annotations

import jwt
import pytest
from fastapi.testclient import TestClient

from app.auth.security import InvalidTokenError, decode_token
from app.config.settings import Settings
from app.jarvis.redis_store import RedisSessionStore
from app.jarvis.sessions import InMemorySessionStore, SessionAccessDenied
from app.main import create_app


class TestProductionSafetyConfig:
    def test_production_rejects_default_jwt_secret(self) -> None:
        s = Settings(
            environment="production",
            jarvis_vault_secret_key="strong-vault-secret-key-for-prod",
            jarvis_allow_unauthenticated=False,
        )
        with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"):
            s.validate_production_safety()

    def test_production_rejects_empty_vault_secret(self) -> None:
        s = Settings(
            environment="production",
            jwt_secret_key="x" * 40,
            jarvis_vault_secret_key="",
            jarvis_allow_unauthenticated=False,
        )
        with pytest.raises(RuntimeError, match="JARVIS_VAULT_SECRET_KEY"):
            s.validate_production_safety()

    def test_production_rejects_unauthenticated_mode(self) -> None:
        s = Settings(
            environment="production",
            jwt_secret_key="x" * 40,
            jarvis_vault_secret_key="strong-vault-secret-key-for-prod",
            jarvis_allow_unauthenticated=True,
        )
        with pytest.raises(RuntimeError, match="JARVIS_ALLOW_UNAUTHENTICATED"):
            s.validate_production_safety()


class TestTokenTypeClaim:
    def test_token_missing_type_claim_is_rejected(self) -> None:
        s = Settings(jwt_secret_key="unit-test-secret-key-32-bytes-min!")
        token = jwt.encode(
            {"sub": "user-1", "exp": 4102444800},
            s.jwt_secret_key.get_secret_value(),
            algorithm=s.jwt_algorithm,
        )
        with pytest.raises(InvalidTokenError, match="type"):
            decode_token(token, expected_type="access", settings=s)


class TestSessionStoreHardening:
    def test_cross_tenant_session_access_denied_in_memory(self) -> None:
        store = InMemorySessionStore(max_sessions=10)
        store.get_or_create("shared-id", user_id="alice", domain="career")
        with pytest.raises(SessionAccessDenied):
            store.get_or_create("shared-id", user_id="bob", domain="career")

    def test_bounded_lru_eviction(self) -> None:
        store = InMemorySessionStore(max_sessions=2)
        store.get_or_create("s1", user_id="u1")
        store.get_or_create("s2", user_id="u2")
        # Touch s1 so s2 becomes oldest
        assert store.get("s1") is not None
        store.get_or_create("s3", user_id="u3")
        assert store.get("s1") is not None
        assert store.get("s2") is None
        assert store.get("s3") is not None

    def test_redis_store_returns_live_in_memory_session_first(self) -> None:
        class FailingOrStaleRedis:
            def get(self, key: str) -> str:
                return (
                    '{"session_id":"live-1","user_id":"alice","domain":"career",'
                    '"created_at":"2026-01-01T00:00:00+00:00"}'
                )

            def set(self, key: str, value: str, ex: int | None = None) -> bool:
                return True

        mem = InMemorySessionStore()
        store = RedisSessionStore(redis_client=FailingOrStaleRedis(), in_memory_store=mem)  # type: ignore[arg-type]
        s = store.get_or_create("live-1", user_id="alice", domain="career")
        s.candidate_input = {"text": "keep me"}
        # Must return the SAME live object, not rebuild from Redis
        fetched = store.get("live-1")
        assert fetched is s
        assert fetched is not None and fetched.candidate_input == {"text": "keep me"}


class TestRouteSecurityHardening:
    def _client(self) -> TestClient:
        from tests.support import make_settings

        return TestClient(create_app(make_settings(elevenlabs_api_key="dummy-key")))

    def test_voice_tts_rejects_path_traversal_voice_id(self) -> None:
        with self._client() as tc:
            res = tc.post(
                "/api/voice/tts",
                json={"text": "Hello world", "voice_id": "../../admin"},
            )
        assert res.status_code == 400
        assert res.json()["detail"]["code"] == "invalid_voice_id"

    def test_security_headers_and_request_id_present(self) -> None:
        with self._client() as tc:
            res = tc.get("/healthz")
        assert res.status_code == 200
        assert res.headers["X-Content-Type-Options"] == "nosniff"
        assert res.headers["X-Frame-Options"] == "DENY"
        assert res.headers.get("X-Request-ID")

    def test_unknown_api_path_returns_404_not_spa_html(self) -> None:
        with self._client() as tc:
            res = tc.get("/api/does-not-exist-anywhere")
        assert res.status_code == 404
        assert "text/html" not in res.headers.get("content-type", "")

    def test_ats_audit_does_not_leak_local_resume_file(self) -> None:
        with self._client() as tc:
            res = tc.post("/api/resume/ats-audit", json={})
        assert res.status_code == 400

    def test_custom_tailor_without_resume_returns_400_not_local_file(self) -> None:
        with self._client() as tc:
            res = tc.post(
                "/api/resume/custom-tailor",
                json={"title": "ML Engineer", "jd_text": "Python and SQL required."},
            )
        assert res.status_code == 400
