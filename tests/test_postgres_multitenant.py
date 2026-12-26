"""PostgreSQL integration tests for Phase 13 multi-tenant tables and token revocation.

Requires a reachable PostgreSQL instance (provisioned automatically in GitHub
Actions CI). Honors ``JARVIS_REQUIRE_POSTGRES_TESTS=1`` so CI fails instead of
silently skipping if PostgreSQL is unreachable.
"""

from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.auth.revocation import TokenRevocationStore
from app.config.settings import get_settings
from app.db.models import (
    Base,
    PipelineRunORM,
    ResumeArtifactORM,
    RevokedTokenORM,
    SavedJobORM,
    UserLlmPreferenceORM,
    UserORM,
)
from app.db.session import create_session_factory


def _resolve_database_url() -> str:
    return os.environ.get("JARVIS_TEST_DATABASE_URL") or get_settings().database_url


@pytest.fixture(scope="module")
def pg_engine():
    url = _resolve_database_url()
    connect_args = (
        {"connect_timeout": 3}
        if sa.engine.url.make_url(url).get_backend_name() == "postgresql"
        else {}
    )
    engine = sa.create_engine(url, pool_pre_ping=True, connect_args=connect_args)
    try:
        with engine.connect() as conn:
            conn.execute(sa.text("SELECT 1"))
    except Exception as exc:
        engine.dispose()
        msg = f"PostgreSQL unavailable for multi-tenant integration tests ({type(exc).__name__})"
        if os.environ.get("JARVIS_REQUIRE_POSTGRES_TESTS") == "1":
            pytest.fail(msg)
        pytest.skip(msg)

    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def _clean_tables(pg_engine):
    yield
    with pg_engine.begin() as conn:
        for table in (
            "revoked_tokens",
            "user_llm_preferences",
            "pipeline_runs",
            "resume_artifacts",
            "saved_jobs",
            "users",
        ):
            conn.execute(sa.text(f"DELETE FROM {table}"))


@pytest.fixture
def pg_session_factory(pg_engine) -> sessionmaker[Session]:
    return create_session_factory(pg_engine)


def _create_user(session: Session, email: str) -> UserORM:
    u = UserORM(
        id=uuid.uuid4(),
        email=email,
        hashed_password="hashed-password-placeholder",
        is_active=True,
    )
    session.add(u)
    session.commit()
    session.refresh(u)
    return u


class TestPostgresMultiTenantIsolation:
    def test_same_job_key_and_resume_hash_allowed_across_tenants(
        self, pg_session_factory
    ) -> None:
        with pg_session_factory() as s:
            alice = _create_user(s, "alice@tenant.test")
            bob = _create_user(s, "bob@tenant.test")

            s.add(SavedJobORM(user_id=alice.id, job_key="gh:42", title="ML Eng", status="saved"))
            s.add(SavedJobORM(user_id=bob.id, job_key="gh:42", title="ML Eng", status="applied"))
            s.add(
                ResumeArtifactORM(
                    user_id=alice.id, content_sha256="b" * 64, profile_json={"skills": ["Python"]}
                )
            )
            s.add(
                ResumeArtifactORM(
                    user_id=bob.id, content_sha256="b" * 64, profile_json={"skills": ["Go"]}
                )
            )
            s.commit()

            alice_jobs = s.scalars(sa.select(SavedJobORM).where(SavedJobORM.user_id == alice.id)).all()
            bob_jobs = s.scalars(sa.select(SavedJobORM).where(SavedJobORM.user_id == bob.id)).all()
            assert [j.status for j in alice_jobs] == ["saved"]
            assert [j.status for j in bob_jobs] == ["applied"]

    def test_duplicate_saved_job_within_same_tenant_rejected(self, pg_session_factory) -> None:
        with pg_session_factory() as s:
            alice = _create_user(s, "dup@tenant.test")
            s.add(SavedJobORM(user_id=alice.id, job_key="gh:99", status="saved"))
            s.commit()

            s.add(SavedJobORM(user_id=alice.id, job_key="gh:99", status="applied"))
            with pytest.raises(IntegrityError):
                s.commit()
            s.rollback()

    def test_invalid_saved_job_status_rejected_by_check_constraint(
        self, pg_session_factory
    ) -> None:
        with pg_session_factory() as s:
            alice = _create_user(s, "chk@tenant.test")
            s.add(SavedJobORM(user_id=alice.id, job_key="gh:101", status="hacked_status"))
            with pytest.raises(IntegrityError):
                s.commit()
            s.rollback()

    def test_deleting_alice_cascades_only_alice_records(self, pg_session_factory) -> None:
        with pg_session_factory() as s:
            alice = _create_user(s, "del-alice@tenant.test")
            bob = _create_user(s, "keep-bob@tenant.test")

            for u, rid in ((alice, "run-alice"), (bob, "run-bob")):
                s.add(SavedJobORM(user_id=u.id, job_key="gh:shared", status="saved"))
                s.add(
                    ResumeArtifactORM(
                        user_id=u.id, content_sha256="c" * 64, profile_json={"owner": u.email}
                    )
                )
                s.add(
                    PipelineRunORM(
                        run_id=rid,
                        user_id=u.id,
                        session_id=f"sess-{u.email}",
                        jobs_count=3,
                        matches_count=1,
                    )
                )
                s.add(
                    UserLlmPreferenceORM(
                        user_id=u.id,
                        routing_enabled=True,
                        preferred_provider="openai",
                        fallback_providers=[],
                    )
                )
            s.commit()

            s.delete(alice)
            s.commit()

            assert s.scalars(sa.select(SavedJobORM)).all()[0].user_id == bob.id
            assert s.scalars(sa.select(ResumeArtifactORM)).all()[0].user_id == bob.id
            assert s.scalars(sa.select(PipelineRunORM)).all()[0].user_id == bob.id
            assert s.scalars(sa.select(UserLlmPreferenceORM)).all()[0].user_id == bob.id


class TestPostgresDurableTokenRevocation:
    def test_concurrent_claim_once_allows_strictly_one_winner(self, pg_session_factory) -> None:
        jti = f"race-{uuid.uuid4().hex}"
        store = TokenRevocationStore()

        def _attempt(_i: int) -> bool:
            with pg_session_factory() as s:
                return store.claim_once(jti, ttl_seconds=300, db=s)

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(_attempt, range(6)))

        assert results.count(True) == 1
        assert results.count(False) == 5

        # Survives a brand-new TokenRevocationStore instance (simulating another worker/pod).
        fresh_store = TokenRevocationStore()
        with pg_session_factory() as s:
            assert fresh_store.is_revoked(jti, db=s) is True

    def test_revoked_token_expiry_row_is_pruned(self, pg_session_factory) -> None:
        old_jti = f"expired-{uuid.uuid4().hex}"
        with pg_session_factory() as s:
            s.add(
                RevokedTokenORM(
                    jti=old_jti,
                    expires_at=datetime.now(UTC) - timedelta(seconds=10),
                )
            )
            s.commit()

        store = TokenRevocationStore()
        with pg_session_factory() as s:
            assert store.claim_once(f"new-{uuid.uuid4().hex}", ttl_seconds=60, db=s) is True
            assert s.scalar(sa.select(RevokedTokenORM).where(RevokedTokenORM.jti == old_jti)) is None
