"""Health and readiness endpoints.

`/healthz` is a liveness probe with no dependencies.
`/readyz` verifies database connectivity. The check is a FastAPI dependency
so tests (and future wiring) can override it without touching the route.
"""

from __future__ import annotations

import logging

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from app.observability.metrics import metrics_registry

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])


def _database_healthy(request: Request) -> bool:
    engine = getattr(request.app.state, "db_engine", None)
    if engine is None:
        return False
    try:
        with engine.connect() as connection:
            connection.execute(sa.text("SELECT 1"))
    except Exception:
        logger.warning("database readiness probe failed", exc_info=True)
        return False
    return True


@router.get("/healthz")
def liveness() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
def readiness(
    database_healthy: bool = Depends(_database_healthy),
) -> Response:
    if not database_healthy:
        return Response(
            content='{"status":"not_ready","database":"unavailable"}',
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            media_type="application/json",
        )
    return Response(
        content='{"status":"ready","database":"ok"}',
        media_type="application/json",
    )


@router.get("/metrics")
def prometheus_metrics(request: Request) -> Response:
    """Prometheus text exposition metrics (PII-free, normalized route labels)."""
    settings = getattr(request.app.state, "settings", None)
    if settings is not None and not getattr(settings, "metrics_enabled", True):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    return Response(
        content=metrics_registry.render_prometheus(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )
