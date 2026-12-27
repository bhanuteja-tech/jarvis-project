"""Phase C unit tests: sensitive guard, frame diff, Set-of-Mark, and Vision routing."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.computer.agent import LLMComputerAgent
from app.computer.tools import COMPUTER_TOOLS_BY_NAME
from app.desktop.screen_observer import (
    ScreenObserver,
    compute_frame_diff,
    draw_set_of_mark_overlay,
)
from app.desktop.sensitive_guard import (
    SensitiveScreenResult,
    check_sensitive_screen,
    cloud_upload_allowed,
)
from app.llm.vision_provider import analyze_with_privacy_policy


def test_sensitive_screen_guard_blocks_passwords_auth_and_banking() -> None:
    assert check_sensitive_screen(focused_is_password=True).blocked is True
    assert check_sensitive_screen(window_title="Bitwarden Vault").blocked is True
    assert check_sensitive_screen(window_title="User Account Control").blocked is True
    assert check_sensitive_screen(window_title="Google Chrome - Incognito").blocked is True
    assert check_sensitive_screen(url="https://example.com/login").blocked is True
    assert check_sensitive_screen(url="https://www.paypal.com/checkout").blocked is True
    assert check_sensitive_screen(window_title="My Secret App", custom_blocklist=("secret app",)).blocked is True

    safe = check_sensitive_screen(window_title="Notepad - notes.txt", url="https://github.com/fastapi")
    assert safe.blocked is False

    # local_only forbids cloud upload even for non-sensitive windows
    allowed, reason = cloud_upload_allowed("local_only", screen_check=safe)
    assert allowed is False and "local_only" in (reason or "")

    # hybrid allows non-sensitive but blocks sensitive
    assert cloud_upload_allowed("hybrid", screen_check=safe)[0] is True
    assert cloud_upload_allowed("hybrid", screen_check=SensitiveScreenResult(True, "pw"))[0] is False


def test_frame_diff_detects_identical_vs_changed_frames() -> None:
    Image = pytest.importorskip("PIL.Image")
    img_a = Image.new("L", (160, 90), color=20)
    img_b = Image.new("L", (160, 90), color=20)
    img_c = Image.new("L", (160, 90), color=200)

    changed_first, ratio_first = compute_frame_diff(None, img_a)
    assert changed_first is True and ratio_first == 1.0

    changed_same, ratio_same = compute_frame_diff(img_a, img_b)
    assert changed_same is False and ratio_same == 0.0

    changed_diff, ratio_diff = compute_frame_diff(img_a, img_c)
    assert changed_diff is True and ratio_diff > 0.5


def test_set_of_mark_overlay_annotates_copy_without_mutating_original() -> None:
    Image = pytest.importorskip("PIL.Image")
    base = Image.new("RGB", (400, 300), color=(0, 0, 0))
    elements = [{"id": 1, "rect": [50, 50, 150, 100]}]
    out = draw_set_of_mark_overlay(base, elements)
    assert out is not base
    assert out.size == base.size
    # Border pixel should now be cyan rather than black
    assert out.getpixel((50, 50)) != (0, 0, 0)
    assert base.getpixel((50, 50)) == (0, 0, 0)


def test_screen_observer_blocks_sensitive_window_without_capturing() -> None:
    wc = MagicMock()
    wc.get_active_window.return_value = {"title": "1Password — Personal Vault"}
    obs = ScreenObserver(window_controller=wc)
    res = obs.capture_frame_in_memory()
    assert res["success"] is False
    assert res["blocked"] is True
    assert res["error"] == "sensitive_screen_blocked"


@pytest.mark.asyncio
async def test_analyze_with_privacy_policy_enforces_local_only_and_blocks() -> None:
    cloud = MagicMock()
    cloud.enabled = True
    cloud.analyze_frame = AsyncMock(return_value={"success": True, "provider": "gemini_vision", "text": "cloud"})

    local = MagicMock()
    local.analyze_frame = AsyncMock(return_value={"success": True, "provider": "ollama_vision", "text": "local"})

    # Sensitive screen blocks BOTH cloud and local
    blocked = await analyze_with_privacy_policy(
        jpeg_bytes=b"\xff\xd8\xff",
        prompt="what is shown?",
        privacy_mode="cloud_fast",
        screen_check=SensitiveScreenResult(blocked=True, reason="password_manager"),
        local_provider=local,
        cloud_provider=cloud,
    )
    assert blocked["blocked"] is True
    cloud.analyze_frame.assert_not_called()
    local.analyze_frame.assert_not_called()

    # local_only NEVER calls cloud provider
    res_local = await analyze_with_privacy_policy(
        jpeg_bytes=b"\xff\xd8\xff",
        prompt="what is shown?",
        privacy_mode="local_only",
        local_provider=local,
        cloud_provider=cloud,
    )
    assert res_local["provider"] == "ollama_vision"
    cloud.analyze_frame.assert_not_called()
    local.analyze_frame.assert_awaited_once()

    # hybrid uses cloud when safe and enabled
    res_cloud = await analyze_with_privacy_policy(
        jpeg_bytes=b"\xff\xd8\xff",
        prompt="what is shown?",
        privacy_mode="hybrid",
        local_provider=local,
        cloud_provider=cloud,
    )
    assert res_cloud["provider"] == "gemini_vision"
    cloud.analyze_frame.assert_awaited_once()


def test_phase_c_tool_registered_and_system0_routing() -> None:
    assert "capture_screen_frame" in COMPUTER_TOOLS_BY_NAME
    agent = LLMComputerAgent()
    d = agent._system0_deterministic_decision("capture screen")
    assert d is not None and d["tool"] == "capture_screen_frame"


@pytest.mark.asyncio
async def test_agent_execute_tool_dispatches_capture_screen_frame() -> None:
    from unittest.mock import patch

    agent = LLMComputerAgent()
    fake_frame = {"success": True, "action": "capture_frame", "frame": object(), "message": "ok"}
    with patch(
        "app.desktop.screen_observer.default_screen_observer.capture_frame_in_memory",
        return_value=fake_frame,
    ) as mock_cap:
        res = await agent._execute_tool("capture_screen_frame", {})
    assert res["success"] is True
    assert "frame" not in res
    mock_cap.assert_called_once()
