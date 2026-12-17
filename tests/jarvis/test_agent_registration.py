"""WebSocket agent-client role checks."""

from app.api.routes.jarvis import _is_agent_client


def test_agent_client_requires_explicit_agent_client_type_or_flag() -> None:
    assert _is_agent_client("agent", None)
    assert _is_agent_client(None, "true")
    assert not _is_agent_client(None, None)
    assert not _is_agent_client("web", "false")
    assert not _is_agent_client("Agent", "TRUE")
