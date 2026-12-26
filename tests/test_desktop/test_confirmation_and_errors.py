"""Regression tests for live-QA computer control fixes.

Covers:
1. send_message / prepare_message parsing ("send message to Alice saying hi").
2. Non-retryable missing-directory errors failing immediately without tripping
   the stagnation circuit breaker.
3. Single-use confirmation interlock (structured confirm_action + chat phrases)
   in JarvisOrchestrator and planner short-circuit on confirmed_action.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from app.computer.agent import LLMComputerAgent
from app.config.settings import get_settings
from app.jarvis.orchestrator import JarvisOrchestrator
from app.jarvis.sessions import ComputerSession, InMemorySessionStore


class _FakeEmitter:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def emit(self, event_type: Any, **payload: Any) -> None:
        name = event_type.value if hasattr(event_type, "value") else str(event_type)
        self.events.append((name, payload))


def test_send_message_saying_preserves_recipient_and_body() -> None:
    agent = LLMComputerAgent()
    d = agent._semantic_reasoner_fallback("send message to Alice saying hi")
    assert d is not None
    assert d["tool"] == "prepare_message"
    assert d["arguments"]["recipient"] == "Alice"
    assert d["arguments"]["message"] == "hi"
    assert d["arguments"]["platform"] == "whatsapp"


def test_send_whatsapp_message_saying_preserves_body() -> None:
    agent = LLMComputerAgent()
    d = agent._semantic_reasoner_fallback(
        "send a whatsapp message to Bob saying running 5 mins late"
    )
    assert d is not None
    assert d["tool"] == "prepare_message"
    assert d["arguments"]["recipient"] == "Bob"
    assert d["arguments"]["message"] == "running 5 mins late"


def test_send_short_message_still_works() -> None:
    agent = LLMComputerAgent()
    d = agent._semantic_reasoner_fallback("send hi to Alice")
    assert d is not None
    assert d["tool"] == "prepare_message"
    assert d["arguments"]["recipient"] == "Alice"
    assert d["arguments"]["message"] == "hi"


def test_send_bare_message_without_body_does_not_misparse() -> None:
    agent = LLMComputerAgent()
    d = agent._semantic_reasoner_fallback("send message to Alice")
    assert d["decision"] == "ask_user" or d.get("arguments", {}).get("message", "").lower() != "message"


@pytest.mark.asyncio
async def test_missing_directory_fails_with_real_reason_not_circuit_breaker() -> None:
    agent = LLMComputerAgent()

    # Fake harness returns a truthful non-retryable missing-directory error.
    async def _fake_execute(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "success": False,
            "directory": arguments.get("directory"),
            "message": (
                f"I couldn't inspect the {arguments.get('directory')} folder "
                "because it does not exist on this system."
            ),
        }

    agent._execute_tool = _fake_execute  # type: ignore[method-assign]
    agent.observer = MagicMock()
    agent.observer.observe.return_value = {
        "active_application": "File Explorer",
        "active_window_title": "Main Display",
        "current_directory": "C:\\Users\\test\\Music",
        "browser": {},
    }

    events = [
        ev
        async for ev in agent.run(
            "how many files are available in nonexistent_qa_xyz_folder"
        )
    ]
    types = [e["agent_event_type"] for e in events]
    assert "circuit_breaker_tripped" not in types
    assert "task_failed" in types

    failed = next(e for e in events if e["agent_event_type"] == "task_failed")
    assert "nonexistent_qa_xyz_folder" in failed["reason"]
    assert "does not exist" in failed["reason"]
    assert "stopped changing" not in failed["reason"]


@pytest.mark.asyncio
async def test_confirm_action_decline_clears_pending_and_cancels() -> None:
    orch = JarvisOrchestrator(get_settings(), session_store=InMemorySessionStore())
    session = ComputerSession(session_id="sess-decline", user_id="u1", created_at="now")
    session.lock_domain()
    agent = LLMComputerAgent()
    agent.state.pending_confirmation = {
        "tool": "prepare_message",
        "arguments": {"recipient": "Alice", "message": "hi", "platform": "whatsapp"},
        "prompt": "Ready to send 'hi' to Alice via whatsapp. Should I send it?",
        "task_id": "task_123",
    }
    session.computer_agent = agent  # type: ignore[attr-defined]

    emitter = _FakeEmitter()
    await orch.handle_message(
        session,
        {"type": "confirm_action", "action_id": "task_123", "approved": False, "mode": "computer"},
        send=lambda env: _noop(emitter, env),
    )

    assert agent.state.pending_confirmation is None
    assert any(
        ev_type == "task_cancelled"
        for ev_type, _ in emitter.events
    )


async def _noop(emitter: _FakeEmitter, env: dict[str, Any]) -> None:
    emitter.events.append((str(env.get("type")), env.get("data") or {}))


@pytest.mark.asyncio
async def test_confirm_action_mismatch_does_not_clear_or_execute() -> None:
    orch = JarvisOrchestrator(get_settings(), session_store=InMemorySessionStore())
    session = ComputerSession(session_id="sess-mismatch", user_id="u1", created_at="now")
    session.lock_domain()
    agent = LLMComputerAgent()
    agent.state.pending_confirmation = {
        "tool": "prepare_message",
        "arguments": {"recipient": "Alice", "message": "hi", "platform": "whatsapp"},
        "prompt": "Ready to send 'hi' to Alice via whatsapp. Should I send it?",
        "task_id": "task_real",
    }
    session.computer_agent = agent  # type: ignore[attr-defined]

    emitter = _FakeEmitter()
    await orch.handle_message(
        session,
        {"type": "confirm_action", "action_id": "task_wrong", "approved": True, "mode": "computer"},
        send=lambda env: _noop(emitter, env),
    )

    assert agent.state.pending_confirmation is not None
    assert any(ev_type == "error" for ev_type, _ in emitter.events)


@pytest.mark.asyncio
async def test_chat_cancel_action_clears_pending_confirmation() -> None:
    orch = JarvisOrchestrator(get_settings(), session_store=InMemorySessionStore())
    session = ComputerSession(session_id="sess-chat-cancel", user_id="u1", created_at="now")
    session.lock_domain()
    agent = LLMComputerAgent()
    agent.state.pending_confirmation = {
        "tool": "prepare_message",
        "arguments": {"recipient": "Alice", "message": "hi", "platform": "whatsapp"},
        "prompt": "Ready to send 'hi' to Alice via whatsapp. Should I send it?",
        "task_id": "task_cancel_1",
    }
    session.computer_agent = agent  # type: ignore[attr-defined]

    emitter = _FakeEmitter()
    await orch.handle_message(
        session,
        {"type": "chat", "text": "cancel action", "mode": "computer"},
        send=lambda env: _noop(emitter, env),
    )

    assert agent.state.pending_confirmation is None
    assert any(ev_type == "task_cancelled" for ev_type, _ in emitter.events)


@pytest.mark.asyncio
async def test_confirmed_action_short_circuits_planner_once() -> None:
    agent = LLMComputerAgent()
    called: list[tuple[str, dict[str, Any]]] = []

    async def _fake_execute(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        called.append((tool_name, arguments))
        return {"success": True, "message": "Sent 'hi' to Alice."}

    agent._execute_tool = _fake_execute  # type: ignore[method-assign]
    agent.observer = MagicMock()
    agent.observer.observe.return_value = {
        "active_application": "WhatsApp",
        "active_window_title": "WhatsApp",
        "current_directory": "",
        "browser": {},
    }

    # Ensure planner is NOT called for the confirmed dispatch itself.
    async def _fail_decide(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Planner should not be called on confirmed action dispatch")

    agent._decide_next_action = _fail_decide  # type: ignore[method-assign]

    events = [
        ev
        async for ev in agent.run(
            "Ready to send 'hi' to Alice via whatsapp. Should I send it?",
            confirmed_action={
                "tool": "prepare_message",
                "arguments": {"recipient": "Alice", "message": "hi", "platform": "whatsapp"},
            },
            max_iterations=1,
        )
    ]

    assert called == [
        ("send_message", {"recipient": "Alice", "message": "hi", "platform": "whatsapp"})
    ]
    assert any(e["agent_event_type"] == "step_done" for e in events)
