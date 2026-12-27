"""FastAPI application factory.

Run locally with::

    uvicorn app.main:create_app --factory --reload

The application is created through a factory so tests and future entry
points can inject their own `Settings` (and therefore database URL).
"""

from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.routes.auth import router as auth_router
from app.api.routes.devices import router as devices_router
from app.api.routes.health import router as health_router
from app.api.routes.jarvis import router as jarvis_router
from app.api.routes.llm import router as llm_router
from app.api.routes.voice import router as voice_router
from app.auth.revocation import revocation_store
from app.config.settings import Settings, get_settings
from app.db.session import create_db_engine, create_session_factory
from app.logging_setup import configure_logging
from app.middleware.rate_limit import RateLimiter
from app.observability.metrics import metrics_registry

logger = logging.getLogger(__name__)


class SPAStaticFiles(StaticFiles):
    """Serve static files for single-page applications with index.html fallback.

    Never hijacks ``/api/`` or ``/ws/`` 404s with ``index.html``.
    """

    async def get_response(self, path: str, scope):
        raw_path = (scope.get("path") or "").lstrip("/")
        is_api_or_ws = raw_path.startswith(("api/", "ws/")) or raw_path in {"api", "ws"}
        try:
            response = await super().get_response(path, scope)
            if response.status_code == 404 and not is_api_or_ws:
                return await super().get_response("index.html", scope)
            return response
        except StarletteHTTPException as ex:
            if ex.status_code == 404 and not is_api_or_ws:
                return await super().get_response("index.html", scope)
            raise


def _build_redis_client(redis_url: str):
    """Best-effort shared Redis client for multi-worker rate limiting & revocation."""
    if not redis_url or not redis_url.strip():
        return None
    try:
        import redis

        return redis.from_url(
            redis_url,
            decode_responses=True,
            socket_timeout=1.0,
            socket_connect_timeout=1.0,
        )
    except Exception as exc:  # noqa: BLE001 - fall back to DB / memory
        logger.warning("Redis client unavailable (%s)", type(exc).__name__)
        return None


def _start_dev_voice_and_orb_helpers(resolved: Settings) -> None:
    """Warm up local Whisper/Kokoro and auto-launch the Windows floating orb in dev.

    Strictly skipped in production, CI, and pytest so tests stay offline and fast.
    """
    import os
    import socket
    import subprocess
    import sys
    import threading

    if resolved.environment != "development" or "PYTEST_CURRENT_TEST" in os.environ:
        return

    if os.environ.get("JARVIS_VOICE_WARMUP", "true").strip().lower() not in {"0", "false", "no"}:
        def _warmup() -> None:
            try:
                from app.voice.stt import default_whisper_engine

                default_whisper_engine._ensure_loaded(resolved)  # noqa: SLF001
            except Exception as exc:  # noqa: BLE001
                logger.debug("Whisper warmup skipped: %s", exc)
            try:
                from app.voice.tts import default_kokoro_engine

                default_kokoro_engine._ensure_loaded(resolved)  # noqa: SLF001
            except Exception as exc:  # noqa: BLE001
                logger.debug("Kokoro warmup skipped: %s", exc)

        threading.Thread(target=_warmup, name="jarvis-voice-warmup", daemon=True).start()

    if (
        sys.platform == "win32"
        and os.environ.get("JARVIS_AUTOSTART_ORB", "true").strip().lower() not in {"0", "false", "no"}
    ):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.15)
                if probe.connect_ex(("127.0.0.1", 47621)) == 0:
                    return  # Floating orb already running
        except OSError:
            pass
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen(
                [sys.executable, "-m", "app.desktop.floating_orb"],
                creationflags=creationflags,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            logger.info("Auto-launched always-on-top Jarvis Floating Desktop Orb")
        except Exception as exc:  # noqa: BLE001
            logger.debug("Floating orb auto-launch skipped: %s", exc)


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or get_settings()
    resolved.validate_production_safety()
    configure_logging(resolved.log_level)

    engine = create_db_engine(resolved.database_url)
    session_factory = create_session_factory(engine)
    redis_client = _build_redis_client(resolved.redis_url) if resolved.environment == "production" else None
    rate_limiter = RateLimiter(redis_client=redis_client)
    if redis_client is not None:
        revocation_store.attach_redis(redis_client)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        logger.info("application starting up env=%s", resolved.environment)
        _start_dev_voice_and_orb_helpers(resolved)
        try:
            yield
        finally:
            logger.info("disposing database engine")
            engine.dispose()

    application = FastAPI(
        title="Jarvis Job Discovery",
        version="0.2.0",
        description="Job discovery, JD understanding, matching, tailoring "
        "and validation with an agentic Jarvis interface.",
        lifespan=lifespan,
    )

    @application.middleware("http")
    async def security_and_request_id_middleware(request: Request, call_next):
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
        request.state.request_id = request_id
        start_t = time.perf_counter()
        path = request.url.path

        # Apply sliding-window rate limiting to API routes (never health/metrics/static).
        if resolved.rate_limit_enabled and path.startswith("/api/"):
            client_ip = (
                request.headers.get("x-forwarded-for", "").split(",")[0].strip()
                or (request.client.host if request.client else "unknown")
            )
            is_auth = path.startswith("/api/auth/") and path != "/api/auth/me"
            limit = (
                resolved.rate_limit_auth_per_minute
                if is_auth
                else resolved.rate_limit_api_per_minute
            )
            bucket = f"{'auth' if is_auth else 'api'}:{client_ip}"
            allowed, remaining, retry_after = rate_limiter.check(bucket, limit=limit)
            if not allowed:
                duration_s = time.perf_counter() - start_t
                metrics_registry.record_request(request.method, path, 429, duration_s)
                resp = JSONResponse(
                    status_code=429,
                    content={
                        "detail": "Rate limit exceeded. Please retry later.",
                        "request_id": request_id,
                    },
                    headers={
                        "Retry-After": str(retry_after),
                        "X-RateLimit-Limit": str(limit),
                        "X-RateLimit-Remaining": "0",
                        "X-Request-ID": request_id,
                        "X-Content-Type-Options": "nosniff",
                    },
                )
                return resp
            rl_headers = {
                "X-RateLimit-Limit": str(limit),
                "X-RateLimit-Remaining": str(remaining),
            }
        else:
            rl_headers = {}

        response = await call_next(request)
        duration_s = time.perf_counter() - start_t
        if not path.startswith("/metrics"):
            metrics_registry.record_request(
                request.method, path, response.status_code, duration_s
            )
        response.headers["X-Request-ID"] = request_id
        for k, v in rl_headers.items():
            response.headers.setdefault(k, v)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Permissions-Policy", "geolocation=(), camera=()"
        )
        return response

    @application.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        request_id = getattr(request.state, "request_id", "unknown")
        logger.exception("unhandled exception request_id=%s path=%s", request_id, request.url.path)
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error", "request_id": request_id},
        )

    # Configurable CORS middleware (never hardcoded in production).
    cors_origins = resolved.cors_origins_list
    if cors_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        )

    application.include_router(health_router)
    application.include_router(auth_router)
    application.include_router(devices_router)
    application.include_router(jarvis_router)
    application.include_router(llm_router)
    application.include_router(voice_router)

    # Serve React frontend from build directory if available, otherwise static
    frontend_dir = Path(__file__).resolve().parent / "static" / "dist"
    static_dir = Path(__file__).resolve().parent / "static"

    if frontend_dir.is_dir():
        application.mount(
            "/", SPAStaticFiles(directory=str(frontend_dir), html=True), name="frontend"
        )
    else:
        if static_dir.is_dir():
            application.mount("/", StaticFiles(directory=str(static_dir), html=True), name="static")

    # Available immediately (not only within the lifespan) so probes and
    # tests can access wiring without running startup events.
    application.state.db_engine = engine
    application.state.db_session_factory = session_factory
    application.state.rate_limiter = rate_limiter
    application.state.settings = resolved

    return application


app = create_app()
