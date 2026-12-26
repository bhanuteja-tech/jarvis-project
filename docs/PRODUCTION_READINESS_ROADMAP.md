# Production Readiness & Scale Roadmap (100K -> 1M+ Users)

This document captures the concrete engineering gaps identified during the
production audit and the phased build plan after completing the immediate P0
bug/security fixes.

## What Was Fixed Immediately (P0 Audit)

- **Database pool exhaustion (`app/db/session.py`)**: Replaced per-request
  `create_engine()` calls with reuse of the application-scoped pooled engine
  (`pool_size=10`, `max_overflow=20`, `pool_recycle=1800`) attached to
  `app.state`.
- **Batch DB upsert (`app/db/queries.py`)**: Replaced N+1 per-job `SELECT`
  loop with chunked batched lookup (`tuple_(source, source_job_id).in_(...)`)
  and intra-batch deduplication.
- **Session split-brain & OOM (`app/jarvis/sessions.py`, `app/jarvis/redis_store.py`,
  `app/api/routes/jarvis.py`, `app/api/routes/llm.py`)**: Unified API and
  WebSocket session storage, returned live in-memory session handles before
  Redis reconstruction, added bounded LRU eviction, enforced cross-tenant
  `user_id` ownership checks, replaced deprecated `setex()` with `set(ex=...)`,
  and added `socket_connect_timeout`.
- **PII / personal data leak & zero-fabrication violations (`app/api/routes/jarvis.py`,
  `app/jarvis/orchestrator.py`)**: Removed all hardcoded reads of
  `bhanu_teja_resume.txt` and personal project facts from API/orchestrator
  paths. Removed fabricated metric bullet fallback and restored explicit
  zero-fabrication guard instructions in `copilot-chat/stream`.
- **Security hardening**:
  - `app/api/routes/voice.py`: Strict `voice_id` allowlist regex (blocks URL
    path traversal/SSRF) and scrubbed upstream error bodies.
  - `app/api/routes/jarvis.py`: Bounded upload read (`max_bytes + 1`) before
    RAM buffering; graceful WS handling for malformed JSON; fixed `F821 Domain`
    and `candidate_profile is None` crash.
  - `app/auth/security.py` & `app/api/routes/auth.py`: Reject tokens missing
    an explicit `type` claim; catch `IntegrityError` on concurrent registration
    (409 instead of 500); support JSON body on `/api/auth/refresh`.
  - `app/config/settings.py` & `app/desktop/vault.py`: Added `environment`,
    configurable `cors_allow_origins`, and fail-fast production checks blocking
    default JWT/vault secrets and unauthenticated mode.
  - `app/main.py`: Security headers (`nosniff`, `DENY`, `Referrer-Policy`,
    `Permissions-Policy`), `X-Request-ID`, safe global 500 handler, and
    `SPAStaticFiles` fix so unknown `/api/*` and `/ws/*` paths return 404 JSON
    instead of `index.html`.
- **Runtime bug & test isolation**: Fixed `NoneType.lower()` crash in
  `app/computer/agent.py`; isolated `tests/conftest.py` from developer `.env`
  LLM flags; injected `fake_resolver` and `fake_sleeper` into offline tests.
- **Frontend resilience**: Wired `AuthPage.tsx` to real `/api/auth/login` and
  `/api/auth/register` endpoints; upgraded `useWebSocket.ts` with exponential
  backoff + jitter, unmount cancellation, and JWT token forwarding.
- **Deployment & CI baseline**: Added multi-stage non-root `Dockerfile`,
  `docker-compose.yml`, `.dockerignore`, and `.github/workflows/ci.yml`.

---

## Next Phase — What Must Be Built for 1M+ Users

### Phase 13A: Multi-Tenant Persistence & Distributed State (Weeks 1–2)
1. **Persist user artifacts in PostgreSQL** (replace in-memory stores):
   - Add tables for `resumes`, `tailored_resumes`, `saved_jobs`, `runs`, and
     `llm_preferences` with strict `user_id UUID REFERENCES users(id) ON DELETE CASCADE`.
   - Migrate `user_credentials.user_id` from `String(128)` to a proper foreign
     key UUID with row-level tenant enforcement.
   - Use PostgreSQL `INSERT ... ON CONFLICT (source, source_job_id) DO UPDATE`
     in `upsert_jobs` so concurrent ingestion workers never collide.
2. **Distributed WebSocket fan-out**:
   - Move from process-local `agent_ws` / `_runs` to Redis Pub/Sub / Streams
     so any API pod can route events or `action_request` messages to the pod
     holding the user's WebSocket.
3. **Object storage for resumes & exports**:
   - Store uploaded PDF/DOCX files and generated tailored PDFs in S3/GCS/R2
     with short-lived signed URLs, malware scanning, and encryption at rest.

### Phase 13B: Security, Auth & Abuse Protection (Weeks 2–3)
1. **Enforce JWT auth + ownership on all REST endpoints**:
   - Currently `/api/resume/*`, `/api/jobs/saved`, `/api/voice/tts`, `/api/traces`,
     and `/api/llm/preferences` need `Depends(get_current_user)` in production
     mode (with optional anonymous demo sessions strictly sandboxed).
2. **Move refresh tokens to HttpOnly, Secure, SameSite=Lax cookies** and store
   hashed refresh-token JTIs in Redis for immediate revocation/logout and reuse
   detection.
3. **Distributed rate limiting & quotas (Redis sliding window)**:
   - Strict per-IP limits on `/api/auth/login` & `/register`.
   - Per-user token/TTS/discovery quotas to prevent API bill exhaustion.
4. **Separate Computer Control from Career SaaS runtime**:
   - Never run OS-level `subprocess` / `uiautomation` on multi-tenant API pods.
     Keep desktop automation strictly inside the user-local `jarvis_agent` binary.
5. **Decommission legacy `app/static/` vanilla SPA** once React `frontend/`
   covers 100% of flows to cut duplicate surface area and bugs.

### Phase 13C: Async Workers, Caching & LLM Cost Control (Weeks 3–4)
1. **Durable background job queue (ARQ / Celery / Temporal)**:
   - Move job discovery, JD analysis, matching, tailoring, and PDF rendering
     off the FastAPI event loop onto autoscaled worker pools with idempotency
     keys and dead-letter queues.
2. **PgBouncer + read replicas**:
   - Place PgBouncer in transaction-pooling mode in front of PostgreSQL; route
     search/feed reads to read replicas; add `pgvector` or OpenSearch for
     sub-50ms semantic job discovery across millions of postings.
3. **Shared `httpx.AsyncClient` pools & circuit breakers**:
   - Reuse persistent HTTP clients (voice, LLM providers, job sources) via app
     lifespan instead of creating a new TCP/TLS pool per request.
4. **LLM cost & latency engineering**:
   - Cache deterministic JD analyses by content SHA-256 (same JD analyzed once
     across 10,000 candidates = 99% cost reduction).
   - Add per-tenant daily token budgets and structured output validation.

### Phase 13D: Observability, SRE & Compliance (Week 4+)
1. **Structured JSON logging + PII redaction processor** (no raw emails,
   phones, tokens, or resume text in logs).
2. **OpenTelemetry + Prometheus + Sentry**:
   - Trace WS -> orchestrator -> graph nodes -> DB/LLM calls.
   - Track SLOs: p95 latency, WS disconnect rate, truth-guard rejection rate,
     LLM error/fallback rate, DB pool saturation, queue depth.
3. **Compliance & trust**:
   - Automated GDPR export/delete endpoint (`/api/account/me`).
   - Database backups + tested point-in-time recovery (PITR).
   - Load testing (k6/Locust) against staging before production launches.
   - Remove tracked local artifact `jarvis.db` from git history/HEAD.
