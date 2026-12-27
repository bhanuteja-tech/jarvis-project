"""Tests for generalized WhatsApp messaging and VS Code/Python script workflows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.computer.agent import ComputerAgent
from app.computer.firewall import SemanticFirewall
from app.desktop.dev_controller import open_in_vscode, run_python_script
from app.desktop.messaging_controller import MessagingController
from app.desktop.state import ComputerState


class _FakeInput:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def hotkey(self, keys: list[str]) -> dict[str, Any]:
        self.calls.append(("hotkey", keys))
        return {"success": True}

    def press_key(self, key: str) -> dict[str, Any]:
        self.calls.append(("press_key", key))
        return {"success": True}

    def type_text(self, text: str) -> dict[str, Any]:
        self.calls.append(("type_text", text))
        return {"success": True}


class _FakeWindowCtrl:
    def __init__(self, win: dict[str, Any] | None) -> None:
        self.win = win
        self.focused: list[int] = []

    def find_window(self, query: str, app_canonical: str | None = None) -> dict[str, Any] | None:
        return self.win

    def bring_to_front(self, hwnd: int) -> bool:
        self.focused.append(hwnd)
        return True


class _FakeAppCtrl:
    def open_application(self, name: str) -> dict[str, Any]:
        return {"success": False}


class _FakeUI:
    is_available = False


def test_general_whatsapp_intent_parsing_for_any_contact_and_message() -> None:
    agent = ComputerAgent()

    p1 = agent._system0_deterministic_decision(
        "open my whatsapp and search for Lohith and send him hi"
    )
    assert p1 is not None and p1["tool"] == "prepare_message"
    assert p1["arguments"]["recipient"] == "Lohith"
    assert p1["arguments"]["message"] == "hi"

    p2 = agent._system0_deterministic_decision(
        "open whatsapp and then send good morning to Alice"
    )
    assert p2 is not None and p2["tool"] == "prepare_message"
    assert p2["arguments"]["recipient"] == "Alice"
    assert p2["arguments"]["message"] == "good morning"

    p3 = agent._semantic_reasoner_fallback("message Sarah saying running 5 min late")
    assert p3["tool"] == "prepare_message"
    assert p3["arguments"]["recipient"] == "Sarah"
    assert p3["arguments"]["message"] == "running 5 min late"


def test_messaging_controller_uses_safe_sendinput_and_never_fabricates_send() -> None:
    inp = _FakeInput()
    win = {"hwnd": 42, "window_id": "w42", "title": "WhatsApp"}
    state = ComputerState()
    ctrl = MessagingController(
        app_controller=_FakeAppCtrl(),  # type: ignore[arg-type]
        window_controller=_FakeWindowCtrl(win),  # type: ignore[arg-type]
        ui_automation=_FakeUI(),  # type: ignore[arg-type]
        input_controller=inp,  # type: ignore[arg-type]
        state=state,
    )

    prep = ctrl.prepare_message("Lohith", "Hi 'team' {test} +100%")
    assert prep["success"] is True
    assert prep["needs_confirmation"] is True
    assert prep["contact_verified"] is False  # honest when UIA unavailable
    assert ("hotkey", ["ctrl", "f"]) in inp.calls
    assert ("type_text", "Lohith") in inp.calls

    # Execute after confirmation uses Unicode type_text (zero shell/SendKeys injection)
    sent = ctrl.execute_confirmed_send()
    assert sent["success"] is True
    assert ("type_text", "Hi 'team' {test} +100%") in inp.calls
    assert ("press_key", "enter") in inp.calls

    # When WhatsApp window disappears, never fabricate send success
    ctrl_missing = MessagingController(
        app_controller=_FakeAppCtrl(),  # type: ignore[arg-type]
        window_controller=_FakeWindowCtrl(None),  # type: ignore[arg-type]
        ui_automation=_FakeUI(),  # type: ignore[arg-type]
        input_controller=inp,  # type: ignore[arg-type]
        state=ComputerState(),
    )
    ctrl_missing.state.pending_confirmation = {
        "type": "send_message",
        "app": "whatsapp",
        "recipient": "Bob",
        "message": "hello",
    }
    fail_res = ctrl_missing.execute_confirmed_send()
    assert fail_res["success"] is False
    assert fail_res["error"] == "whatsapp_window_missing"


def test_dev_controller_guards_and_runs_calculator_script(tmp_path: Path) -> None:
    assert open_in_vscode(r"C:\Windows")["success"] is False
    assert run_python_script(r"C:\Windows\System32\x.py")["success"] is False

    txt = tmp_path / "notes.txt"
    txt.write_text("hi", encoding="utf-8")
    bad_ext = run_python_script(str(txt))
    assert bad_ext["success"] is False
    assert bad_ext["error"] == "invalid_file_type"

    calc = tmp_path / "calculator.py"
    calc.write_text(
        "def add(a, b): return a + b\n"
        "def mul(a, b): return a * b\n"
        "print(f'2+3={add(2,3)} 4*5={mul(4,5)}')\n",
        encoding="utf-8",
    )
    res = run_python_script(str(calc))
    assert res["success"] is True
    assert res["returncode"] == 0
    assert "2+3=5 4*5=20" in res["stdout"]

    fw = SemanticFirewall()
    v = fw.validate_tool_call("run_python_script", {"path": str(calc)}, context={})
    assert v.valid is True
    assert v.requires_confirmation is True


def test_vscode_and_run_py_system0_routes() -> None:
    agent = ComputerAgent()
    p_open = agent._system0_deterministic_decision("open my_calc in vs code")
    assert p_open is not None and p_open["tool"] == "open_in_vscode"
    assert p_open["arguments"]["path"] == "my_calc"

    p_run = agent._system0_deterministic_decision("run python script calc/calculator.py")
    assert p_run is not None and p_run["tool"] == "run_python_script"
    assert p_run["arguments"]["path"] == "calc/calculator.py"


def test_firewall_allows_prepare_message_but_gates_send_message() -> None:
    fw = SemanticFirewall()
    args = {"recipient": "Lohith", "message": "hi", "platform": "whatsapp"}
    v_prep = fw.validate_tool_call("prepare_message", args, context={})
    assert v_prep.valid is True
    assert v_prep.requires_confirmation is False

    v_send = fw.validate_tool_call("send_message", args, context={})
    assert v_send.valid is True
    assert v_send.requires_confirmation is True

    v_send_ok = fw.validate_tool_call("send_message", args, context={}, confirmed=True)
    assert v_send_ok.valid is True
    assert v_send_ok.requires_confirmation is False


def test_harness_confirmed_send_executes_send_not_prepare() -> None:
    from unittest.mock import MagicMock

    from app.desktop.agent_harness import AgentHarness

    state = ComputerState()
    harness = AgentHarness(state=state)
    harness.messaging_controller = MagicMock()
    harness.messaging_controller.execute_confirmed_send.return_value = {
        "success": True,
        "action": "send_message",
        "message": "I sent the message to Lohith in Whatsapp.",
    }
    res = harness.send_message("Lohith", "hi", platform="whatsapp", confirmed=True)
    assert res["success"] is True
    harness.messaging_controller.execute_confirmed_send.assert_called_once()
    harness.messaging_controller.prepare_message.assert_not_called()


def test_recipient_matching_distinguishes_chelli_from_lohith() -> None:
    from app.desktop.messaging_controller import _recipient_matches_label, _recipient_score

    lohith_row = "1 unread message Lohith.. 4:25 pm Sticker"
    chelli_row = "Chelli ❣️ Yesterday https://netmirror.gg/10/en-in"

    assert _recipient_matches_label("Chelli", chelli_row) is True
    assert _recipient_matches_label("Chelli", lohith_row) is False
    assert _recipient_matches_label("Lohith", lohith_row) is True
    assert _recipient_matches_label("Lohith", chelli_row) is False
    assert _recipient_score("Chelli", chelli_row) > _recipient_score("Chelli", lohith_row)


def test_execute_confirmed_send_refuses_wrong_open_chat_header() -> None:
    inp = _FakeInput()
    win = {"hwnd": 99, "window_id": "w99", "title": "WhatsApp"}

    class _UiaAvailable:
        is_available = True

    state = ComputerState()
    state.pending_confirmation = {
        "type": "send_message",
        "app": "whatsapp",
        "recipient": "Chelli",
        "message": "hii",
    }
    ctrl = MessagingController(
        app_controller=_FakeAppCtrl(),  # type: ignore[arg-type]
        window_controller=_FakeWindowCtrl(win),  # type: ignore[arg-type]
        ui_automation=_UiaAvailable(),  # type: ignore[arg-type]
        input_controller=inp,  # type: ignore[arg-type]
        state=state,
    )
    # Simulate Lohith's chat still being open instead of Chelli!
    ctrl._verify_active_chat_matches = lambda hwnd, rec: (False, "Lohith..")  # type: ignore[method-assign]

    res = ctrl.execute_confirmed_send()
    assert res["success"] is False
    assert res["error"] == "recipient_mismatch"
    assert "Lohith.." in res["message"]
    assert "Chelli" in res["message"]
    # CRITICAL: zero characters typed, zero Enter pressed!
    assert inp.calls == []
