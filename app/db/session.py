"""Engine and session construction for the primary PostgreSQL database."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Lock

from fastapi import Request
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

_engine_lock = Lock()
_cached_engines: dict[str, tuple[Engine, sessionmaker[Session]]] = {}


def create_db_engine(database_url: str) -> Engine:
    kwargs: dict[str, object] = {"pool_pre_ping": True}
    if not database_url.startswith("sqlite"):
        kwargs.update(
            {
                "pool_size": 10,
                "max_overflow": 20,
                "pool_recycle": 1800,
                "pool_timeout": 30,
            }
        )
        if database_url.startswith("postgresql"):
            kwargs["connect_args"] = {"connect_timeout": 2}
    return create_engine(database_url, **kwargs)


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, class_=Session)


def _get_or_create_cached_factory(database_url: str) -> sessionmaker[Session]:
    with _engine_lock:
        entry = _cached_engines.get(database_url)
        if entry is None:
            engine = create_db_engine(database_url)
            factory = create_session_factory(engine)
            _cached_engines[database_url] = (engine, factory)
            return factory
        return entry[1]


def dispose_cached_engines() -> None:
    """Dispose cached module-level engines (used on shutdown or in tests)."""
    with _engine_lock:
        for engine, _ in _cached_engines.values():
            engine.dispose()
        _cached_engines.clear()


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    """Transactional scope: commit on success, rollback on any failure."""
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db(request: Request) -> Iterator[Session]:
    """FastAPI dependency yielding a transactional database session.

    Reuses the application-scoped pooled engine attached to ``app.state``
    instead of constructing a new connection pool on every request.
    """
    factory: sessionmaker[Session] | None = getattr(
        request.app.state, "db_session_factory", None
    )
    if factory is None:
        engine: Engine | None = getattr(request.app.state, "db_engine", None)
        if engine is not None:
            factory = create_session_factory(engine)
            request.app.state.db_session_factory = factory
        else:
            from app.config.settings import get_settings

            factory = _get_or_create_cached_factory(get_settings().database_url)

    with session_scope(factory) as session:
        yield session


__all__ = [
    "create_db_engine",
    "create_session_factory",
    "dispose_cached_engines",
    "get_db",
    "session_scope",
]
