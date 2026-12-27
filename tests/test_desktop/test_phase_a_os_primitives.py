"""Phase A unit tests: OS primitives, path/hotkey safety, and Redis offline backoff."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.computer.agent import LLMComputerAgent
from app.computer.context import TypedContext
from app.computer.firewall import SemanticFirewall
from app.computer.tools import COMPUTER_TOOLS_BY_NAME
from app.desktop.filesystem_controller import FileSystemController
from app.desktop.input_controller import (
    InputController,
    hotkey_requires_confirmation,
    is_blocked_hotkey,
    normalize_hotkey_names,
)
from app.desktop.os_backend import (
    MonitorInfo,
    is_protected_path,
    normalize_to_pixels,
    pixels_to_absolute_sendinput,
    pixels_to_normalized,
)
from app.desktop.system_controller import SystemController
from app.jarvis.redis_store import RedisSessionStore
from app.jarvis.sessions import ComputerSession, InMemorySessionStore

# ---------------------------------------------------------------------------
# Coordinate normalization & multi-monitor DPI math
# ---------------------------------------------------------------------------


def test_coordinate_normalization_primary_and_negative_origin() -> None:
    primary = MonitorInfo(0, 0, 0, 1920, 1080, 0, 0, 1920, 1040, True, 1.0)
    assert normalize_to_pixels(0, 0, primary) == (0, 0)
    assert normalize_to_pixels(1000, 1000, primary) == (1919, 1079)
    assert normalize_to_pixels(500, 500, primary) == (960, 540)

    # Secondary monitor positioned left of primary (negative X origin) at 150% DPI
    left_mon = MonitorInfo(1, -2560, 0, 2560, 1440, -2560, 0, 2560, 1380, False, 1.5)
    px, py = normalize_to_pixels(500, 500, left_mon)
    assert -2560 <= px < 0
    assert 0 <= py < 1440
    nx, ny = pixels_to_normalized(px, py, left_mon)
    assert abs(nx - 500) <= 1
    assert abs(ny - 500) <= 1

    # Virtual desktop absolute Win32 mapping across negative origin
    ax, ay = pixels_to_absolute_sendinput(-2560, 0, -2560, 0, 4480, 1440)
    assert (ax, ay) == (0, 0)
    ax2, ay2 = pixels_to_absolute_sendinput(1919, 1439, -2560, 0, 4480, 1440)
    assert ax2 == 65535
    assert ay2 == 65535


# ---------------------------------------------------------------------------
# Protected paths & hotkey safety
# ---------------------------------------------------------------------------


def test_protected_path_blocks_system_and_secret_locations(tmp_path: Path) -> None:
    for bad in (
        "C:\\Windows\\System32\\cmd.exe",
        "C:\\Program Files\\test\\file.txt",
        str(tmp_path / ".ssh" / "id_rsa"),
        str(tmp_path / ".env"),
        str(tmp_path / ".env.production"),
        str(tmp_path / ".." / "escape.txt"),
    ):
        blocked, reason = is_protected_path(bad)
        assert blocked is True, f"Expected blocked for {bad}"
        assert reason

    ok_file = tmp_path / "notes.txt"
    blocked, reason = is_protected_path(ok_file)
    assert blocked is False
    assert reason is None


def test_hotkey_safety_and_firewall() -> None:
    assert normalize_hotkey_names(["Control", "Alt", "Del"]) == ["ctrl", "alt", "delete"]
    assert is_blocked_hotkey(["ctrl", "alt", "delete"]) is True
    assert is_blocked_hotkey(["Control", "Alt", "Del"]) is True
    assert hotkey_requires_confirmation(["alt", "f4"]) is True
    assert hotkey_requires_confirmation(["meta", "l"]) is True
    assert hotkey_requires_confirmation(["ctrl", "s"]) is False

    fw = SemanticFirewall()
    ctx = TypedContext()

    res_blocked = fw.validate_tool_call("hotkey", {"keys": ["ctrl", "alt", "delete"]}, ctx)
    assert res_blocked.valid is False
    assert "blocked" in (res_blocked.rejection_reason or "").lower()

    res_confirm = fw.validate_tool_call("hotkey", {"keys": ["alt", "f4"]}, ctx)
    assert res_confirm.valid is True
    assert res_confirm.requires_confirmation is True

    res_lock = fw.validate_tool_call("lock_screen", {}, ctx)
    assert res_lock.valid is True
    assert res_lock.requires_confirmation is True

    res_power = fw.validate_tool_call("power_action", {"action": "restart"}, ctx)
    assert res_power.valid is True
    assert res_power.requires_confirmation is True

    res_prot = fw.validate_tool_call("trash_path", {"path": "C:\\Windows\\System32\\foo"}, ctx)
    assert res_prot.valid is False


def test_input_controller_respects_cancel_check() -> None:
    ic = InputController()
    ic.set_cancel_check(lambda: True)
    res = ic.mouse_click(100, 100)
    assert res["success"] is False
    assert res.get("cancelled") is True
    res_t = ic.type_text("hello")
    assert res_t["success"] is False
    assert res_t.get("cancelled") is True


# ---------------------------------------------------------------------------
# System controller & secret redaction
# ---------------------------------------------------------------------------


def test_system_status_and_clipboard_secret_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    sc = SystemController()
    status = sc.get_system_status()
    assert status["success"] is True
    assert "CPU" in status["message"]
    assert "RAM" in status["message"]
    assert isinstance(status["monitors"], list) and len(status["monitors"]) >= 1

    monkeypatch.setitem(
        sys.modules,
        "pyperclip",
        SimpleNamespace(paste=lambda: "sk-1234567890abcdefghijklmnop"),
    )
    clip = sc.clipboard_read()
    assert clip["success"] is True
    assert clip["redacted"] is True
    assert "sk-123456" not in clip["text"]

    monkeypatch.setitem(
        sys.modules,
        "pyperclip",
        SimpleNamespace(paste=lambda: "hello world"),
    )
    clip2 = sc.clipboard_read()
    assert clip2["success"] is True
    assert clip2["redacted"] is False
    assert clip2["text"] == "hello world"


# ---------------------------------------------------------------------------
# Safe reversible filesystem operations
# ---------------------------------------------------------------------------


def test_filesystem_safe_crud_and_recycle_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    fs = FileSystemController()

    folder = tmp_path / "jarvis_demo"
    res_dir = fs.create_folder(str(folder))
    assert res_dir["success"] is True
    assert folder.is_dir()
    assert res_dir["undo_hint"]["tool"] == "trash_path"

    txt = folder / "note.txt"
    res_file = fs.create_text_file(str(txt), "hello")
    assert res_file["success"] is True
    assert txt.read_text(encoding="utf-8") == "hello"

    # Refuse silent overwrite
    res_dup = fs.create_text_file(str(txt), "new content")
    assert res_dup["success"] is False
    assert res_dup["error"] == "already_exists"
    assert txt.read_text(encoding="utf-8") == "hello"

    # Rename
    res_ren = fs.rename_path(str(txt), "renamed.txt")
    assert res_ren["success"] is True
    renamed = folder / "renamed.txt"
    assert renamed.is_file()
    assert res_ren["undo_hint"]["arguments"]["new_name"] == "note.txt"

    # Copy & Move
    sub = tmp_path / "archive"
    fs.create_folder(str(sub))
    res_copy = fs.copy_path(str(renamed), str(sub))
    assert res_copy["success"] is True
    assert (sub / "renamed.txt").is_file()

    sub2 = tmp_path / "moved"
    fs.create_folder(str(sub2))
    res_move = fs.move_path(str(renamed), str(sub2))
    assert res_move["success"] is True
    assert (sub2 / "renamed.txt").is_file()
    assert not renamed.exists()

    # Trash uses send2trash (never silent unlink)
    mock_trash = MagicMock()
    monkeypatch.setitem(sys.modules, "send2trash", SimpleNamespace(send2trash=mock_trash))
    res_trash = fs.trash_path(str(sub2 / "renamed.txt"))
    assert res_trash["success"] is True
    assert res_trash["recoverable"] is True
    mock_trash.assert_called_once()


# ---------------------------------------------------------------------------
# Phase A registry & System-0 command recognition
# ---------------------------------------------------------------------------


def test_phase_a_tools_registered_and_system0_routing() -> None:
    for tool_name in (
        "mouse_move",
        "mouse_click",
        "mouse_drag",
        "mouse_scroll",
        "type_text",
        "press_key",
        "hotkey",
        "list_windows",
        "move_resize_window",
        "snap_window",
        "get_system_status",
        "get_volume",
        "set_volume",
        "toggle_mute",
        "set_dark_mode",
        "clipboard_read",
        "clipboard_write",
        "create_folder",
        "create_text_file",
        "rename_path",
        "move_path",
        "copy_path",
        "trash_path",
        "lock_screen",
        "power_action",
    ):
        assert tool_name in COMPUTER_TOOLS_BY_NAME, f"Missing tool: {tool_name}"

    agent = LLMComputerAgent()
    assert agent._system0_deterministic_decision("system status")["tool"] == "get_system_status"
    assert agent._system0_deterministic_decision("set volume to 45%")["arguments"]["level"] == 45
    assert agent._system0_deterministic_decision("mute")["arguments"]["muted"] is True
    assert agent._system0_deterministic_decision("turn on dark mode")["arguments"]["enabled"] is True
    assert agent._system0_deterministic_decision("list windows")["tool"] == "list_windows"
    snap = agent._system0_deterministic_decision("snap chrome left")
    assert snap["tool"] == "snap_window" and snap["arguments"] == {"window": "chrome", "position": "left"}
    assert agent._system0_deterministic_decision("copy hello world to clipboard")["arguments"]["text"] == "hello world"
    assert agent._system0_deterministic_decision("lock screen")["tool"] == "lock_screen"


# ---------------------------------------------------------------------------
# RedisSessionStore offline cooldown backoff
# ---------------------------------------------------------------------------


def test_redis_store_backoff_avoids_repeated_timeouts() -> None:
    fake_client = MagicMock()
    fake_client.get.side_effect = TimeoutError("Timeout connecting to server")
    fake_client.set.side_effect = TimeoutError("Timeout connecting to server")

    store = RedisSessionStore(
        redis_client=fake_client,
        in_memory_store=InMemorySessionStore(),
        failure_cooldown_seconds=60.0,
    )

    # First miss calls Redis once and trips cooldown
    assert store.get("s1") is None
    assert fake_client.get.call_count == 1

    # Subsequent gets/saves during cooldown skip Redis immediately
    assert store.get("s2") is None
    assert fake_client.get.call_count == 1

    sess = ComputerSession(session_id="s1", user_id="u1", created_at="now")
    assert store.save(sess) is False
    assert fake_client.set.call_count == 0
    assert store.get("s1") is sess

    # Once cooldown expires, Redis is retried cleanly
    store._unavailable_until = 0.0
    fake_client.set.side_effect = None
    assert store.save(sess) is True
    assert fake_client.set.call_count == 1
