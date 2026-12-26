"""Phase B unit tests: Accessibility-first UIA grounding and password redaction."""

from __future__ import annotations

from unittest.mock import MagicMock

from app.computer.agent import LLMComputerAgent
from app.computer.context import TypedContext
from app.computer.firewall import SemanticFirewall
from app.computer.tools import COMPUTER_TOOLS_BY_NAME
from app.desktop.accessibility import (
    UIElementInfo,
    WindowsUIAProvider,
    compute_ui_tree_hash,
    is_sensitive_control,
)


def _sample_elements() -> list[UIElementInfo]:
    return [
        UIElementInfo(
            element_id=1,
            role="button",
            control_type="ButtonControl",
            name="Save",
            automation_id="btnSave",
            left=100,
            top=200,
            right=200,
            bottom=240,
            enabled=True,
        ),
        UIElementInfo(
            element_id=2,
            role="input",
            control_type="EditControl",
            name="Password",
            automation_id="txtPassword",
            left=100,
            top=260,
            right=320,
            bottom=295,
            enabled=True,
            is_password=True,
            value="super-secret-value",
        ),
        UIElementInfo(
            element_id=3,
            role="checkbox",
            control_type="CheckBoxControl",
            name="Dark Mode",
            automation_id="chkDark",
            left=100,
            top=320,
            right=240,
            bottom=350,
            enabled=True,
            toggle_state="off",
        ),
    ]


def test_sensitive_control_detection() -> None:
    assert is_sensitive_control(is_password_flag=True) is True
    assert is_sensitive_control(name="Enter Password") is True
    assert is_sensitive_control(automation_id="txtPasscode") is True
    assert is_sensitive_control(name="API Key") is True
    assert is_sensitive_control(name="Save Document", automation_id="btnSave") is False


def test_password_value_is_always_redacted_and_hash_changes() -> None:
    elems = _sample_elements()
    pw = elems[1]
    assert pw.to_dict()["value"] == "[REDACTED]"
    assert "[REDACTED]" in pw.format_compact()
    assert "super-secret-value" not in pw.format_compact()

    h1 = compute_ui_tree_hash(elems)
    elems_changed = _sample_elements()
    elems_changed[2].toggle_state = "on"
    h2 = compute_ui_tree_hash(elems_changed)
    assert h1 != h2


def test_provider_actions_by_element_id_and_password_block() -> None:
    provider = WindowsUIAProvider()
    invoke_pat = MagicMock()
    btn_ctrl = MagicMock()
    btn_ctrl.GetInvokePattern.return_value = invoke_pat

    toggle_pat = MagicMock()
    toggle_pat.ToggleState = 0

    def _toggle() -> None:
        toggle_pat.ToggleState = 1

    toggle_pat.Toggle.side_effect = _toggle
    chk_ctrl = MagicMock()
    chk_ctrl.GetTogglePattern.return_value = toggle_pat

    elems = _sample_elements()
    provider.cache_snapshot_for_test(elems, {1: btn_ctrl, 3: chk_ctrl})

    # Click invokes native UIA InvokePattern
    res_click = provider.click_element(element_id=1)
    assert res_click["success"] is True
    assert res_click["method"] == "invoke"
    invoke_pat.Invoke.assert_called_once()

    # Password read is redacted
    res_read = provider.read_ui_text(element_id=2)
    assert res_read["success"] is True
    assert res_read["redacted"] is True
    assert res_read["text"] == "[REDACTED]"

    # Password typing is blocked without explicit confirmation
    res_pw = provider.type_into_element("my-secret", element_id=2, confirmed=False)
    assert res_pw["success"] is False
    assert res_pw["requires_confirmation"] is True
    assert res_pw["error"] == "password_field_blocked"

    # Toggle switches off -> on via TogglePattern
    res_tog = provider.set_toggle(element_id=3, state=True)
    assert res_tog["success"] is True
    assert res_tog["state"] == "on"
    toggle_pat.Toggle.assert_called_once()


def test_firewall_gates_password_field_typing() -> None:
    fw = SemanticFirewall()
    ctx = TypedContext()

    res = fw.validate_tool_call("type_into_element", {"name": "Password", "text": "abc"}, ctx)
    assert res.valid is True
    assert res.requires_confirmation is True

    res_ok = fw.validate_tool_call("type_into_element", {"name": "Search box", "text": "abc"}, ctx)
    assert res_ok.valid is True
    assert res_ok.requires_confirmation is False


def test_phase_b_tools_registered_and_system0_routing() -> None:
    for tool_name in (
        "inspect_ui",
        "click_element",
        "type_into_element",
        "set_toggle",
        "read_ui_text",
    ):
        assert tool_name in COMPUTER_TOOLS_BY_NAME

    agent = LLMComputerAgent()
    assert agent._system0_deterministic_decision("inspect ui")["tool"] == "inspect_ui"
    assert agent._system0_deterministic_decision("list buttons")["arguments"]["filter_text"] == "button"
    assert agent._system0_deterministic_decision("click element 4")["arguments"]["element_id"] == 4
    cbtn = agent._system0_deterministic_decision("click Save button")
    assert cbtn["tool"] == "click_element"
    assert cbtn["arguments"] == {"name": "Save", "role": "button"}
    t_el = agent._system0_deterministic_decision("type hello into 2")
    assert t_el["tool"] == "type_into_element"
    assert t_el["arguments"] == {"element_id": 2, "text": "hello"}


async def test_agent_execute_tool_dispatches_phase_b_to_accessibility_provider() -> None:
    from unittest.mock import patch

    agent = LLMComputerAgent()
    fake_res = {"success": True, "action": "inspect_ui", "element_count": 1, "message": "ok"}
    with patch(
        "app.desktop.accessibility.default_accessibility_provider.inspect_ui",
        return_value=fake_res,
    ) as mock_inspect:
        res = await agent._execute_tool("inspect_ui", {"filter_text": "button"})
    assert res == fake_res
    mock_inspect.assert_called_once()
