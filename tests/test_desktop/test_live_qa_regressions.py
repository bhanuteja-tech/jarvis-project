"""Regression tests for bugs found in the live full computer control QA pass."""

from __future__ import annotations

from app.computer.agent import ComputerAgent
from app.computer.context import ActionRecord
from app.computer.firewall import SemanticFirewall


def _agent() -> ComputerAgent:
    return ComputerAgent()


def test_search_github_completes_after_verified_browser_search() -> None:
    agent = _agent()
    act = ActionRecord(
        step_id="step_1",
        tool="browser_search",
        arguments={"query": "FastAPI", "site": "github"},
        result={"success": True, "url": "https://github.com/search?q=FastAPI"},
        observation={"current_url": "https://github.com/search?q=FastAPI"},
        verified=True,
    )
    decision = agent._check_turn_completion([act], "search FastAPI on GitHub")
    assert decision is not None
    assert decision["decision"] == "complete"


def test_compound_open_youtube_and_then_search_advances_to_search() -> None:
    agent = _agent()
    nav = ActionRecord(
        step_id="step_1",
        tool="browser_navigate",
        arguments={"url": "https://www.youtube.com"},
        result={"success": True},
        observation={"current_url": "https://www.youtube.com"},
        verified=True,
    )
    step2 = agent._system0_deterministic_decision(
        "open youtube and then search for fastapi",
        turn_actions=[nav],
    )
    assert step2 is not None
    assert step2["decision"] == "tool_call"
    assert step2["tool"] == "browser_search"
    assert step2["arguments"]["query"].lower() == "fastapi"
    assert step2["arguments"]["site"] == "youtube"


def test_list_monitors_routes_and_formats_display_geometry() -> None:
    agent = _agent()
    step1 = agent._system0_deterministic_decision("list monitors")
    assert step1 is not None
    assert step1["decision"] == "tool_call"
    assert step1["tool"] == "get_system_status"

    act = ActionRecord(
        step_id="step_1",
        tool="get_system_status",
        arguments={},
        result={
            "success": True,
            "monitors": [{"index": 0, "width": 1920, "height": 1080, "primary": True}],
        },
        observation={},
        verified=True,
    )
    done = agent._check_turn_completion([act], "list monitors")
    assert done is not None
    assert done["decision"] == "complete"
    assert "1920x1080" in done["response"]
    assert "primary" in done["response"]


def test_press_alt_f4_routes_to_hotkey_and_requires_confirmation() -> None:
    agent = _agent()
    plan = agent._system0_deterministic_decision("press alt+f4")
    assert plan is not None
    assert plan["decision"] == "tool_call"
    assert plan["tool"] == "hotkey"
    assert plan["arguments"]["keys"] == ["alt", "f4"]

    fw = SemanticFirewall()
    verdict = fw.validate_tool_call("hotkey", plan["arguments"], context={})
    assert verdict.valid is True
    assert verdict.requires_confirmation is True
