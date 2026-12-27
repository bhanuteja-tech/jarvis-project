"""Tests for Ollama vision auto-detection (minicpm-v4.6 / qwen3.5) and Playwright YouTube helpers."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.computer.agent import LLMComputerAgent
from app.computer.live_loop import READ_ONLY_TEACH_TOOLS
from app.computer.tools import COMPUTER_TOOLS_BY_NAME
from app.desktop.playwright_youtube import (
    normalize_quality_label,
    pick_best_quality_option,
)
from app.llm.vision_provider import (
    _TEXT_MODEL_PREFERENCES,
    _VISION_MODEL_PREFERENCES,
    pick_best_model,
)


def test_ollama_model_auto_selection_prefers_minicpm_and_qwen35() -> None:
    installed = ["gemma2:2b", "llama3.2:3b", "qwen2.5-coder:3b", "qwen3.5:4b", "minicpm-v4.6:latest"]
    assert pick_best_model(installed, _VISION_MODEL_PREFERENCES) == "minicpm-v4.6:latest"
    assert pick_best_model(installed, _TEXT_MODEL_PREFERENCES) == "qwen3.5:4b"
    assert pick_best_model(["llava:7b"], _VISION_MODEL_PREFERENCES) == "llava:7b"
    assert pick_best_model([], _VISION_MODEL_PREFERENCES) is None


def test_youtube_quality_selection_exact_and_fallback() -> None:
    assert normalize_quality_label("4K") == "2160p"
    assert normalize_quality_label("full hd") == "1080p"
    assert normalize_quality_label("720p") == "720p"

    opts = ["2160p60 4K", "1440p60 HD", "1080p60 HD", "720p", "480p", "Auto (720p)"]
    assert pick_best_quality_option(opts, "1080p") == ("1080p60 HD", True)
    assert pick_best_quality_option(opts, "4K") == ("2160p60 4K", True)

    opts_hd_only = ["720p", "480p", "360p", "Auto"]
    chosen, exact = pick_best_quality_option(opts_hd_only, "4K")
    assert chosen == "720p" and exact is False


def test_new_tools_registered_and_teach_safe() -> None:
    for name in ("describe_screen", "set_video_quality", "extract_page_items", "open_youtube_channel"):
        assert name in COMPUTER_TOOLS_BY_NAME
    assert "describe_screen" in READ_ONLY_TEACH_TOOLS
    assert "extract_page_items" in READ_ONLY_TEACH_TOOLS
    assert "set_video_quality" not in READ_ONLY_TEACH_TOOLS


@pytest.mark.asyncio
async def test_agent_routes_describe_screen_and_quality_tools() -> None:
    agent = LLMComputerAgent()
    d_screen = agent._system0_deterministic_decision("describe my screen")
    assert d_screen is not None and d_screen["tool"] == "describe_screen"
    assert d_screen["arguments"]["privacy_mode"] == "local_only"

    d_list = agent._system0_deterministic_decision("list videos")
    assert d_list is not None and d_list["tool"] == "extract_page_items"

    with patch(
        "app.desktop.playwright_youtube.default_playwright_controller.set_youtube_quality",
        new_callable=AsyncMock,
        return_value={"success": True, "selected_quality": "1080p60 HD", "exact_match": True, "message": "Switched."},
    ) as mock_q:
        res = await agent._execute_tool("set_video_quality", {"quality": "1080p"})
    assert res["success"] is True
    mock_q.assert_awaited_once_with("1080p")
