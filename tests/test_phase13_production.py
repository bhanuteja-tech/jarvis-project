"""Phase 13 production tests: multi-tenant DB, token revocation, rate limit, metrics, GDPR."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth.revocation import TokenRevocationStore, revocation_store
from app.config.settings import Settings
from app.db.models import (
    PipelineRunORM,
    ResumeArtifactORM,
    RevokedTokenORM,
    SavedJobORM,
    UserLlmPreferenceORM,
    UserORM,
)
from app.db.session import get_db
from app.main import create_app
from app.middleware.rate_limit import RateLimiter
from app.observability.metrics import MetricsRegistry, metrics_registry, normalize_path


@pytest.fixture
def phase13_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_sqlite_fks(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    tables = [
        UserORM.__table__,
        SavedJobORM.__table__,
        ResumeArtifactORM.__table__,
        PipelineRunORM.__table__,
        UserLlmPreferenceORM.__table__,
        RevokedTokenORM.__table__,
    ]
    for tbl in tables:
        tbl.create(bind=engine)

    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = factory()
    try:
        yield db
    finally:
        db.close()
        for tbl in reversed(tables):
            tbl.drop(bind=engine)
        engine.dispose()


@pytest.fixture
def p13_settings() -> Settings:
    return Settings(
        jwt_secret_key="phase13-test-jwt-secret-key-32-bytes!",
        rate_limit_enabled=True,
        rate_limit_auth_per_minute=20,
        rate_limit_api_per_minute=60,
        metrics_enabled=True,
    )


@pytest.fixture
def p13_client(phase13_db, p13_settings):
    revocation_store.clear()
    metrics_registry.reset()
    app = create_app(p13_settings)

    def _override_db():
        yield phase13_db

    app.dependency_overrides[get_db] = _override_db
    with TestClient(app) as tc:
        yield tc
    app.dependency_overrides.clear()
    revocation_store.clear()


class TestTokenRevocationAndRotation:
    def test_refresh_rotates_and_blocks_replay(self, p13_client: TestClient) -> None:
        reg = p13_client.post(
            "/api/auth/register",
            json={"email": "rot@example.com", "password": "Password123!"},
        )
        assert reg.status_code == 201
        old_refresh = reg.json()["refresh_token"]
        # HttpOnly refresh cookie must be set
        assert "jarvis_refresh_token" in reg.cookies

        # First refresh succeeds and rotates
        r1 = p13_client.post("/api/auth/refresh", json={"refresh_token": old_refresh})
        assert r1.status_code == 200
        new_refresh = r1.json()["refresh_token"]
        assert new_refresh != old_refresh

        # Replaying old refresh token must fail with 401
        replay = p13_client.post("/api/auth/refresh", json={"refresh_token": old_refresh})
        assert replay.status_code == 401
        assert "revoked" in replay.json()["detail"].lower()

    def test_logout_revokes_refresh_token(self, p13_client: TestClient) -> None:
        reg = p13_client.post(
            "/api/auth/register",
            json={"email": "out@example.com", "password": "Password123!"},
        )
        refresh_tok = reg.json()["refresh_token"]

        out = p13_client.post("/api/auth/logout", json={"refresh_token": refresh_tok})
        assert out.status_code == 200
        assert out.json() == {"logged_out": True, "token_revoked": True}

        after = p13_client.post("/api/auth/refresh", json={"refresh_token": refresh_tok})
        assert after.status_code == 401

    def test_revocation_store_unit(self) -> None:
        store = TokenRevocationStore(max_entries=2)
        store.revoke("j1", ttl_seconds=60)
        assert store.is_revoked("j1") is True
        assert store.is_revoked("j2") is False
        store.revoke("j2", ttl_seconds=60)
        store.revoke("j3", ttl_seconds=60)
        # j1 evicted due to bounded capacity
        assert store.is_revoked("j1") is False
        assert store.is_revoked("j3") is True


class TestGdprAndMultitenantCascade:
    def test_export_and_cascade_delete(self, p13_client: TestClient, phase13_db) -> None:
        reg = p13_client.post(
            "/api/auth/register",
            json={
                "email": "gdpr@example.com",
                "password": "Password123!",
                "full_name": "GDPR User",
            },
        )
        access_tok = reg.json()["access_token"]
        headers = {"Authorization": f"Bearer {access_tok}"}

        user = phase13_db.scalar(select(UserORM).where(UserORM.email == "gdpr@example.com"))
        assert user is not None

        phase13_db.add(
            SavedJobORM(
                user_id=user.id,
                job_key="greenhouse:123",
                title="Staff Engineer",
                company="Acme",
                status="saved",
            )
        )
        phase13_db.add(
            ResumeArtifactORM(
                user_id=user.id,
                content_sha256="a" * 64,
                filename="resume.pdf",
                profile_json={"skills": ["Python"]},
            )
        )
        phase13_db.add(
            PipelineRunORM(
                run_id="run-gdpr-1",
                user_id=user.id,
                session_id="sess-1",
                jobs_count=5,
                matches_count=2,
            )
        )
        phase13_db.add(
            UserLlmPreferenceORM(
                user_id=user.id,
                routing_enabled=True,
                preferred_provider="openai",
                fallback_providers=["gemini"],
            )
        )
        phase13_db.commit()

        # Export includes user's records and never password hash
        exp = p13_client.get("/api/auth/me/export", headers=headers)
        assert exp.status_code == 200
        data = exp.json()
        assert data["user"]["email"] == "gdpr@example.com"
        assert "hashed_password" not in data["user"]
        assert len(data["saved_jobs"]) == 1
        assert len(data["resumes"]) == 1
        assert len(data["pipeline_runs"]) == 1
        assert data["llm_preferences"]["preferred_provider"] == "openai"

        # Delete account cascades all owned rows
        deleted = p13_client.delete("/api/auth/me", headers=headers)
        assert deleted.status_code == 200
        assert deleted.json() == {"deleted": True}

        assert phase13_db.scalars(select(SavedJobORM)).all() == []
        assert phase13_db.scalars(select(ResumeArtifactORM)).all() == []
        assert phase13_db.scalars(select(PipelineRunORM)).all() == []
        assert phase13_db.scalars(select(UserLlmPreferenceORM)).all() == []

    def test_adversarial_two_user_export_and_delete_isolation(
        self, p13_client: TestClient, phase13_db
    ) -> None:
        reg_a = p13_client.post(
            "/api/auth/register",
            json={"email": "alice_adv@example.com", "password": "Password123!"},
        )
        reg_b = p13_client.post(
            "/api/auth/register",
            json={"email": "bob_adv@example.com", "password": "Password123!"},
        )
        tok_a = reg_a.json()["access_token"]
        tok_b = reg_b.json()["access_token"]
        alice = phase13_db.scalar(select(UserORM).where(UserORM.email == "alice_adv@example.com"))
        bob = phase13_db.scalar(select(UserORM).where(UserORM.email == "bob_adv@example.com"))

        phase13_db.add(
            SavedJobORM(user_id=alice.id, job_key="secret:alice", title="Alice Role", status="saved")
        )
        phase13_db.add(
            SavedJobORM(user_id=bob.id, job_key="secret:bob", title="Bob Role", status="applied")
        )
        phase13_db.commit()

        # Alice sees ONLY Alice's data (even if attempting to pass Bob's user_id query param).
        exp_a = p13_client.get(
            f"/api/auth/me/export?user_id={bob.id}",
            headers={"Authorization": f"Bearer {tok_a}"},
        )
        assert exp_a.status_code == 200
        assert [j["job_key"] for j in exp_a.json()["saved_jobs"]] == ["secret:alice"]

        # Deleting Alice leaves Bob completely intact.
        assert (
            p13_client.delete("/api/auth/me", headers={"Authorization": f"Bearer {tok_a}"}).status_code
            == 200
        )
        exp_b = p13_client.get(
            "/api/auth/me/export",
            headers={"Authorization": f"Bearer {tok_b}"},
        )
        assert exp_b.status_code == 200
        assert [j["job_key"] for j in exp_b.json()["saved_jobs"]] == ["secret:bob"]

    def test_durable_db_revocation_survives_new_store_instance(
        self, p13_client: TestClient, phase13_db
    ) -> None:
        store_worker_a = TokenRevocationStore()
        store_worker_b = TokenRevocationStore()
        assert store_worker_a.claim_once("shared-jti-1", ttl_seconds=120, db=phase13_db) is True
        # Second worker with empty local memory STILL sees it revoked via DB.
        assert store_worker_b.is_revoked("shared-jti-1", db=phase13_db) is True
        assert store_worker_b.claim_once("shared-jti-1", ttl_seconds=120, db=phase13_db) is False


class TestRateLimiterAndMetrics:
    def test_rate_limiter_enforces_limit(self) -> None:
        rl = RateLimiter()
        assert rl.check("ip:1", limit=2, window_seconds=60)[0] is True
        assert rl.check("ip:1", limit=2, window_seconds=60)[0] is True
        allowed, remaining, retry_after = rl.check("ip:1", limit=2, window_seconds=60)
        assert allowed is False
        assert remaining == 0
        assert retry_after >= 1

    def test_middleware_returns_429_when_auth_rate_exceeded(self, phase13_db) -> None:
        tight = Settings(
            jwt_secret_key="phase13-tight-limit-secret-key-32b!",
            rate_limit_enabled=True,
            rate_limit_auth_per_minute=2,
            rate_limit_api_per_minute=100,
        )
        app = create_app(tight)

        def _override_db():
            yield phase13_db

        app.dependency_overrides[get_db] = _override_db
        with TestClient(app) as tc:
            r1 = tc.post("/api/auth/login", json={"email": "a@b.com", "password": "wrong"})
            r2 = tc.post("/api/auth/login", json={"email": "a@b.com", "password": "wrong"})
            r3 = tc.post("/api/auth/login", json={"email": "a@b.com", "password": "wrong"})
        assert r1.status_code == 401
        assert r2.status_code == 401
        assert r3.status_code == 429
        assert r3.headers.get("Retry-After")
        assert r3.headers.get("X-RateLimit-Limit") == "2"

    def test_metrics_normalization_and_endpoint(self, p13_client: TestClient) -> None:
        assert normalize_path("/api/runs/abc-123/result") == "/api/runs/{run_id}/result"
        assert (
            normalize_path("/api/users/12345678-1234-1234-1234-1234567890ab")
            == "/api/users/{id}"
        )

        reg = MetricsRegistry()
        reg.record_request("GET", "/api/runs/r99/result", 200, 0.042)
        reg.record_request("POST", "/api/auth/login", 429, 0.005)
        text = reg.render_prometheus()
        assert 'route="/api/runs/{run_id}/result"' in text
        assert "jarvis_rate_limited_total 1" in text

        p13_client.get("/healthz")
        res = p13_client.get("/metrics")
        assert res.status_code == 200
        assert "jarvis_http_requests_total" in res.text
        assert 'route="/healthz"' in res.text

    def test_metrics_disabled_returns_404(self) -> None:
        app = create_app(Settings(metrics_enabled=False))
        with TestClient(app) as tc:
            assert tc.get("/metrics").status_code == 404


class TestAuthenticatedPersistentRoutes:
    def test_saved_jobs_crud_persists_per_user_and_isolates_tenants(
        self, p13_client: TestClient
    ) -> None:
        tok_a = p13_client.post(
            "/api/auth/register",
            json={"email": "sj_a@example.com", "password": "Password123!"},
        ).json()["access_token"]
        tok_b = p13_client.post(
            "/api/auth/register",
            json={"email": "sj_b@example.com", "password": "Password123!"},
        ).json()["access_token"]
        ha = {"Authorization": f"Bearer {tok_a}"}
        hb = {"Authorization": f"Bearer {tok_b}"}

        # Alice saves a job (no session_id required when authenticated).
        r_save = p13_client.post(
            "/api/jobs/saved",
            headers=ha,
            json={"job_key": "gh:777", "title": "Staff Eng", "company": "Acme"},
        )
        assert r_save.status_code == 200
        assert r_save.json()["saved"] is True

        # Bob cannot see, update, or delete Alice's saved job.
        assert p13_client.get("/api/jobs/saved", headers=hb).json()["jobs"] == []
        assert (
            p13_client.patch(
                "/api/jobs/saved/gh:777", headers=hb, json={"status": "rejected"}
            ).json()["updated"]
            is False
        )
        assert p13_client.delete("/api/jobs/saved/gh:777", headers=hb).json()["removed"] is False

        # Alice updates & lists her own job, then removes it.
        assert (
            p13_client.patch(
                "/api/jobs/saved/gh:777", headers=ha, json={"status": "applied"}
            ).json()["updated"]
            is True
        )
        jobs_a = p13_client.get("/api/jobs/saved", headers=ha).json()["jobs"]
        assert len(jobs_a) == 1
        assert jobs_a[0]["status"] == "applied"
        assert p13_client.delete("/api/jobs/saved/gh:777", headers=ha).json()["removed"] is True
        assert p13_client.get("/api/jobs/saved", headers=ha).json()["jobs"] == []

    def test_saved_jobs_and_prefs_require_auth_in_production(self) -> None:
        prod = Settings(
            environment="production",
            jwt_secret_key="p" * 40,
            jarvis_vault_secret_key="v" * 40,
            jarvis_allow_unauthenticated=False,
        )
        app = create_app(prod)
        with TestClient(app) as tc:
            assert tc.get("/api/jobs/saved").status_code == 401
            assert tc.post("/api/jobs/saved", json={"title": "X"}).status_code == 401
            assert tc.post("/api/llm/preferences", json={}).status_code == 401
