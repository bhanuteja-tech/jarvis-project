"""Pytest configuration. Shared helpers live in ``tests.support``."""

from __future__ import annotations

import os

import pytest

from tests.support import FakeSleeper

# Keep the default unit test suite strictly offline and isolated from any
# developer `.env` credentials/flags (explicit Settings(...) kwargs still win).
os.environ.setdefault("ENVIRONMENT", "test")
os.environ["JARVIS_ASSISTANT_LLM_ENABLED"] = "false"
os.environ["JARVIS_LLM_ROUTING_ENABLED"] = "false"
os.environ["JD_LLM_ENABLED"] = "false"
os.environ["TAILORING_LLM_ENABLED"] = "false"


@pytest.fixture(autouse=True)
def _reset_settings_cache() -> None:
    from app.config.settings import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def fake_sleeper() -> FakeSleeper:
    """A sleep double that records delays instead of blocking."""
    return FakeSleeper()
