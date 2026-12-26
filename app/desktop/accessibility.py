"""Accessibility-first UI Grounding (Windows UIA with cross-platform protocol).

Walks the active application window's accessibility tree under strict depth,
node, and wall-clock budgets, assigns ephemeral turn-scoped integer IDs
(``[1]..[N]``), redacts password fields as ``[REDACTED]``, computes a
deterministic ``ui_tree_hash`` for fast differential verification, and executes
structured actions (invoke / click / type / toggle / read) without pixel guessing.
"""

from __future__ import annotations

import hashlib
import logging
import platform
import re
import time
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from app.desktop.input_controller import default_input_controller
from app.desktop.window_controller import (
    WindowController,
    attach_to_default_desktop,
    default_window_controller,
)

logger = logging.getLogger(__name__)

IS_WINDOWS = platform.system().lower() == "windows"

_INTERACTIVE_CONTROL_TYPES = frozenset({
    "ButtonControl",
    "EditControl",
    "ComboBoxControl",
    "CheckBoxControl",
    "RadioButtonControl",
    "TabItemControl",
    "MenuItemControl",
    "ListItemControl",
    "HyperlinkControl",
    "DocumentControl",
    "SliderControl",
    "TreeItemControl",
    "SplitButtonControl",
    "DataItemControl",
})

_ROLE_LABELS: dict[str, str] = {
    "ButtonControl": "button",
    "EditControl": "input",
    "ComboBoxControl": "dropdown",
    "CheckBoxControl": "checkbox",
    "RadioButtonControl": "radio",
    "TabItemControl": "tab",
    "MenuItemControl": "menu_item",
    "ListItemControl": "list_item",
    "HyperlinkControl": "link",
    "DocumentControl": "document",
    "SliderControl": "slider",
    "TreeItemControl": "tree_item",
    "SplitButtonControl": "split_button",
    "DataItemControl": "data_item",
}

_PASSWORD_HINT_RE = re.compile(
    r"(?i)(?:password|passwd|passcode|pin[\s_-]*code|secret[\s_-]*key|\bcvv\b|\bcvc\b|security[\s_-]*code|api[\s_-]*key)"
)

_UIA_AUTO: Any = None
_UIA_AVAILABLE = False

if IS_WINDOWS:
    attach_to_default_desktop()
    try:
        import uiautomation as _uia_mod  # type: ignore[import-untyped]

        _UIA_AUTO = _uia_mod
        _UIA_AVAILABLE = True
    except Exception as exc:  # noqa: BLE001
        logger.warning("uiautomation unavailable: %s", exc)
        _UIA_AUTO = None
        _UIA_AVAILABLE = False


def is_sensitive_control(
    *,
    is_password_flag: bool = False,
    name: str = "",
    automation_id: str = "",
) -> bool:
    """Return True if a UI control likely holds a password, PIN, or secret."""
    if is_password_flag:
        return True
    combined = f"{name} {automation_id}".strip()
    return bool(combined and _PASSWORD_HINT_RE.search(combined))


@dataclass
class UIElementInfo:
    """Structured snapshot of a single interactive accessibility element."""

    element_id: int
    role: str
    control_type: str
    name: str
    automation_id: str
    left: int
    top: int
    right: int
    bottom: int
    enabled: bool = True
    focused: bool = False
    is_password: bool = False
    value: str | None = None
    toggle_state: str | None = None

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def center(self) -> tuple[int, int]:
        return (self.left + self.right) // 2, (self.top + self.bottom) // 2

    def to_dict(self) -> dict[str, Any]:
        safe_value = "[REDACTED]" if self.is_password else self.value
        return {
            "id": self.element_id,
            "role": self.role,
            "control_type": self.control_type,
            "name": self.name,
            "automation_id": self.automation_id,
            "rect": [self.left, self.top, self.right, self.bottom],
            "center": list(self.center),
            "enabled": self.enabled,
            "focused": self.focused,
            "is_password": self.is_password,
            "value": safe_value,
            "toggle_state": self.toggle_state,
        }

    def format_compact(self) -> str:
        """Compact one-line representation suitable for LLM tool grounding."""
        label = self.name.strip()[:80]
        parts = [f"[{self.element_id}]", self.role]
        if label:
            parts.append(f'"{label}"')
        if self.is_password:
            parts.append("value=[REDACTED]")
        elif self.value:
            val_preview = self.value.strip().replace("\n", " ")[:40]
            parts.append(f'value="{val_preview}"')
        if self.toggle_state is not None:
            parts.append(f"state={self.toggle_state}")
        if not self.enabled:
            parts.append("(disabled)")
        if self.focused:
            parts.append("(focused)")
        return " ".join(parts)


def compute_ui_tree_hash(elements: list[UIElementInfo]) -> str:
    """Compute a stable SHA-256 prefix over element structure and state."""
    h = hashlib.sha256()
    for el in elements:
        val = "[REDACTED]" if el.is_password else (el.value or "")
        row = f"{el.role}|{el.name}|{el.left},{el.top},{el.right},{el.bottom}|{val}|{el.toggle_state}|{el.enabled}\n"
        h.update(row.encode("utf-8", errors="replace"))
    return h.hexdigest()[:16]


@runtime_checkable
class AccessibilityProvider(Protocol):
    """Cross-platform accessibility tree provider (Windows UIA / macOS AX / Linux AT-SPI)."""

    @property
    def is_available(self) -> bool:
        ...

    def inspect_ui(
        self,
        window: str | int | None = None,
        *,
        max_elements: int = 80,
        max_depth: int = 6,
        filter_text: str | None = None,
    ) -> dict[str, Any]:
        ...

    def click_element(
        self,
        element_id: int | None = None,
        *,
        name: str | None = None,
        role: str | None = None,
    ) -> dict[str, Any]:
        ...

    def type_into_element(
        self,
        text: str,
        *,
        element_id: int | None = None,
        name: str | None = None,
        clear_first: bool = True,
        press_enter: bool = False,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        ...

    def set_toggle(
        self,
        *,
        element_id: int | None = None,
        name: str | None = None,
        state: bool | None = None,
    ) -> dict[str, Any]:
        ...

    def read_ui_text(
        self,
        *,
        element_id: int | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        ...


class WindowsUIAProvider:
    """Windows UI Automation accessibility grounding provider."""

    def __init__(
        self,
        window_controller: WindowController | None = None,
        *,
        max_nodes: int = 450,
        budget_ms: float = 350.0,
    ) -> None:
        self.window_controller = window_controller or default_window_controller
        self._max_nodes = max(50, int(max_nodes))
        self._budget_ms = max(50.0, float(budget_ms))
        self._last_elements: dict[int, UIElementInfo] = {}
        self._last_controls: dict[int, Any] = {}
        self._last_hwnd: int | None = None
        self._last_window_title: str = ""
        self._last_hash: str | None = None

    @property
    def is_available(self) -> bool:
        return bool(IS_WINDOWS and _UIA_AVAILABLE and _UIA_AUTO is not None)

    def get_cached_element(self, element_id: int) -> UIElementInfo | None:
        """Return cached element metadata from the most recent ``inspect_ui`` scan."""
        return self._last_elements.get(int(element_id))

    def cache_snapshot_for_test(self, elements: list[UIElementInfo], controls: dict[int, Any] | None = None) -> None:
        """Seed snapshot cache directly for deterministic unit tests."""
        self._last_elements = {e.element_id: e for e in elements}
        self._last_controls = dict(controls or {})
        self._last_hash = compute_ui_tree_hash(elements)

    def _safe_rect(self, ctrl: Any) -> tuple[int, int, int, int] | None:
        try:
            r = ctrl.BoundingRectangle
            if r is None:
                return None
            left, top, right, bottom = int(r.left), int(r.top), int(r.right), int(r.bottom)
            if right <= left or bottom <= top:
                return None
            return left, top, right, bottom
        except Exception:  # noqa: BLE001
            return None

    def _safe_value(self, ctrl: Any, is_pw: bool) -> str | None:
        if is_pw:
            return "[REDACTED]"
        try:
            vp = getattr(ctrl, "GetValuePattern", None)
            if vp:
                pat = vp()
                if pat is not None and hasattr(pat, "Value"):
                    raw = pat.Value
                    if raw is not None and str(raw) != "":
                        return str(raw)[:200]
        except Exception:  # noqa: BLE001
            return None
        return None

    def _safe_toggle_state(self, ctrl: Any) -> str | None:
        try:
            tp = getattr(ctrl, "GetTogglePattern", None)
            if tp:
                pat = tp()
                if pat is not None:
                    st = int(pat.ToggleState)
                    return {0: "off", 1: "on", 2: "indeterminate"}.get(st, str(st))
        except Exception:  # noqa: BLE001
            return None
        return None

    def _resolve_target_hwnd(self, window: str | int | None) -> tuple[int | None, str]:
        if window is None or str(window).strip().lower() in {"", "active", "current"}:
            active = self.window_controller.get_active_window()
            if active:
                return int(active["hwnd"]), str(active.get("title") or "")
            return None, ""
        if isinstance(window, int):
            return window, self.window_controller.get_window_title(window)
        found = self.window_controller.find_window_by_title(str(window))
        if found:
            return int(found["hwnd"]), str(found.get("title") or "")
        return None, ""

    def inspect_ui(
        self,
        window: str | int | None = None,
        *,
        max_elements: int = 80,
        max_depth: int = 6,
        filter_text: str | None = None,
    ) -> dict[str, Any]:
        """Inspect interactive UI controls in the target window under time/node budgets."""
        if not self.is_available:
            return {
                "success": False,
                "action": "inspect_ui",
                "error": "uia_unavailable",
                "elements": [],
                "message": "UI Automation is not available on this platform.",
            }

        attach_to_default_desktop()
        t0 = time.perf_counter()
        hwnd, title = self._resolve_target_hwnd(window)
        if not hwnd:
            return {
                "success": False,
                "action": "inspect_ui",
                "error": "window_not_found",
                "elements": [],
                "message": f"Could not find window '{window}' to inspect.",
            }

        try:
            with _UIA_AUTO.UIAutomationInitializerInThread():
                root = _UIA_AUTO.ControlFromHandle(hwnd)
                if not root:
                    return {
                        "success": False,
                        "action": "inspect_ui",
                        "error": "no_root_control",
                        "elements": [],
                        "message": f"No accessibility root exposed for '{title}'.",
                    }
                return self._walk_root(
                    root,
                    hwnd=hwnd,
                    title=title,
                    t0=t0,
                    max_elements=max_elements,
                    max_depth=max_depth,
                    filter_text=filter_text,
                )
        except Exception as exc:  # noqa: BLE001
            return {
                "success": False,
                "action": "inspect_ui",
                "error": str(exc),
                "elements": [],
                "message": f"Could not attach UI Automation to '{title}': {exc}",
            }

    def _walk_root(
        self,
        root: Any,
        *,
        hwnd: int,
        title: str,
        t0: float,
        max_elements: int = 80,
        max_depth: int = 6,
        filter_text: str | None = None,
    ) -> dict[str, Any]:
        filter_low = (filter_text or "").strip().lower()
        cap = max(1, min(150, int(max_elements)))
        depth_cap = max(1, min(12, int(max_depth)))

        elements: list[UIElementInfo] = []
        controls_map: dict[int, Any] = {}
        nodes_visited = 0
        deadline = t0 + (self._budget_ms / 1000.0)
        truncated = False

        # Breadth-first walk favors top-level interactive chrome over deep DOM leaves.
        queue: list[tuple[Any, int]] = [(root, 0)]
        while queue:
            if nodes_visited >= self._max_nodes or len(elements) >= cap or time.perf_counter() >= deadline:
                truncated = True
                break
            ctrl, depth = queue.pop(0)
            nodes_visited += 1
            try:
                ctype = str(getattr(ctrl, "ControlTypeName", "") or "")
                is_offscreen = bool(getattr(ctrl, "IsOffscreen", False))
            except Exception:  # noqa: BLE001
                continue

            if depth > 0 and not is_offscreen and ctype in _INTERACTIVE_CONTROL_TYPES:
                rect = self._safe_rect(ctrl)
                if rect is not None:
                    try:
                        name = str(getattr(ctrl, "Name", "") or "").strip()
                        auto_id = str(getattr(ctrl, "AutomationId", "") or "").strip()
                        enabled = bool(getattr(ctrl, "IsEnabled", True))
                        focused = bool(getattr(ctrl, "HasKeyboardFocus", False))
                        is_pw_flag = bool(getattr(ctrl, "IsPassword", False))
                    except Exception:  # noqa: BLE001
                        name, auto_id, enabled, focused, is_pw_flag = "", "", True, False, False

                    sensitive = is_sensitive_control(
                        is_password_flag=is_pw_flag,
                        name=name,
                        automation_id=auto_id,
                    )
                    if not filter_low or filter_low in name.lower() or filter_low in _ROLE_LABELS.get(ctype, "").lower():
                        if name or ctype in {"EditControl", "ComboBoxControl", "CheckBoxControl", "DocumentControl", "SliderControl"}:
                            eid = len(elements) + 1
                            info = UIElementInfo(
                                element_id=eid,
                                role=_ROLE_LABELS.get(ctype, ctype.replace("Control", "").lower()),
                                control_type=ctype,
                                name=name[:120],
                                automation_id=auto_id[:80],
                                left=rect[0],
                                top=rect[1],
                                right=rect[2],
                                bottom=rect[3],
                                enabled=enabled,
                                focused=focused,
                                is_password=sensitive,
                                value=self._safe_value(ctrl, sensitive),
                                toggle_state=self._safe_toggle_state(ctrl) if ctype in {"CheckBoxControl", "RadioButtonControl", "ButtonControl"} else None,
                            )
                            elements.append(info)
                            controls_map[eid] = ctrl

            if depth < depth_cap and not is_offscreen:
                try:
                    children = ctrl.GetChildren()
                    for child in children:
                        if len(queue) + nodes_visited >= self._max_nodes * 2:
                            truncated = True
                            break
                        queue.append((child, depth + 1))
                except Exception:  # noqa: BLE001
                    continue

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        tree_hash = compute_ui_tree_hash(elements)
        self._last_elements = {e.element_id: e for e in elements}
        self._last_controls = controls_map
        self._last_hwnd = hwnd
        self._last_window_title = title
        self._last_hash = tree_hash

        compact_lines = [e.format_compact() for e in elements[:20]]
        summary = (
            f"Inspected '{title}': found {len(elements)} interactive element"
            f"{'s' if len(elements) != 1 else ''} in {elapsed_ms:.0f}ms"
            + (" (budget cap reached)." if truncated else ".")
        )
        if compact_lines:
            summary += "\n" + "\n".join(compact_lines)
            if len(elements) > 20:
                summary += f"\n... (+{len(elements) - 20} more elements)"

        return {
            "success": True,
            "action": "inspect_ui",
            "hwnd": hwnd,
            "window_title": title,
            "element_count": len(elements),
            "nodes_visited": nodes_visited,
            "truncated": truncated,
            "elapsed_ms": elapsed_ms,
            "ui_tree_hash": tree_hash,
            "elements": [e.to_dict() for e in elements],
            "compact_tree": [e.format_compact() for e in elements],
            "message": summary,
        }

    def _find_cached(
        self,
        *,
        element_id: int | None = None,
        name: str | None = None,
        role: str | None = None,
    ) -> tuple[UIElementInfo | None, Any | None]:
        if element_id is not None:
            eid = int(element_id)
            if eid in self._last_elements:
                return self._last_elements[eid], self._last_controls.get(eid)
            return None, None

        if name or role:
            name_low = (name or "").strip().lower()
            role_low = (role or "").strip().lower()
            # Re-scan active window if cache is empty or doesn't match.
            def _search() -> tuple[UIElementInfo | None, Any | None]:
                for el in self._last_elements.values():
                    if name_low and name_low not in el.name.lower():
                        continue
                    if role_low and role_low not in (el.role.lower(), el.control_type.lower()):
                        continue
                    return el, self._last_controls.get(el.element_id)
                return None, None

            found = _search()
            if found[0] is not None:
                return found
            if self.is_available:
                self.inspect_ui()
                return _search()
        return None, None

    def _com_context(self) -> Any:
        """Return a thread-safe COM initializer context manager when UIA is active."""
        import contextlib

        if self.is_available and _UIA_AUTO is not None and hasattr(_UIA_AUTO, "UIAutomationInitializerInThread"):
            return _UIA_AUTO.UIAutomationInitializerInThread()
        return contextlib.nullcontext()

    def click_element(
        self,
        element_id: int | None = None,
        *,
        name: str | None = None,
        role: str | None = None,
    ) -> dict[str, Any]:
        """Click or invoke an indexed UI element (falls back to center mouse click)."""
        with self._com_context():
            return self._click_element_inner(element_id=element_id, name=name, role=role)

    def _click_element_inner(
        self,
        element_id: int | None = None,
        *,
        name: str | None = None,
        role: str | None = None,
    ) -> dict[str, Any]:
        info, ctrl = self._find_cached(element_id=element_id, name=name, role=role)
        if info is None:
            label = f"#{element_id}" if element_id is not None else (name or role or "element")
            return {
                "success": False,
                "action": "click_element",
                "error": "element_not_found",
                "message": f"Could not find UI element '{label}'. Run inspect_ui first.",
            }
        if not info.enabled:
            return {
                "success": False,
                "action": "click_element",
                "element_id": info.element_id,
                "error": "element_disabled",
                "message": f"Element [{info.element_id}] '{info.name}' is disabled.",
            }

        method = "invoke"
        clicked = False
        if ctrl is not None:
            try:
                inv = getattr(ctrl, "GetInvokePattern", None)
                if inv:
                    pat = inv()
                    if pat:
                        pat.Invoke()
                        clicked = True
            except Exception as exc:  # noqa: BLE001
                logger.debug("InvokePattern failed for [%d]: %s", info.element_id, exc)

            if not clicked:
                try:
                    sel = getattr(ctrl, "GetSelectionItemPattern", None)
                    if sel:
                        pat = sel()
                        if pat:
                            pat.Select()
                            clicked = True
                            method = "select"
                except Exception as exc:  # noqa: BLE001
                    logger.debug("SelectionItemPattern failed for [%d]: %s", info.element_id, exc)

        if not clicked:
            cx, cy = info.center
            res = default_input_controller.mouse_click(cx, cy, button="left", clicks=1)
            clicked = bool(res.get("success"))
            method = "mouse_click"

        return {
            "success": clicked,
            "action": "click_element",
            "element_id": info.element_id,
            "name": info.name,
            "role": info.role,
            "method": method,
            "center": list(info.center),
            "message": (
                f"Clicked [{info.element_id}] {info.role} '{info.name}' via {method}."
                if clicked
                else f"Failed to click [{info.element_id}] '{info.name}'."
            ),
        }

    def type_into_element(
        self,
        text: str,
        *,
        element_id: int | None = None,
        name: str | None = None,
        clear_first: bool = True,
        press_enter: bool = False,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Type text into an indexed UI element (blocks password fields unless confirmed)."""
        info, ctrl = self._find_cached(element_id=element_id, name=name)
        if info is None:
            label = f"#{element_id}" if element_id is not None else (name or "input")
            return {
                "success": False,
                "action": "type_into_element",
                "error": "element_not_found",
                "message": f"Could not find input element '{label}'. Run inspect_ui first.",
            }
        if info.is_password and not confirmed:
            return {
                "success": False,
                "action": "type_into_element",
                "element_id": info.element_id,
                "requires_confirmation": True,
                "error": "password_field_blocked",
                "message": f"Refused to type into password/sensitive field [{info.element_id}] '{info.name}' without explicit confirmation.",
            }

        ok = False
        method = "value_pattern"
        payload = str(text or "")
        if ctrl is not None and not clear_first:
            pass
        if ctrl is not None:
            try:
                vp = getattr(ctrl, "GetValuePattern", None)
                if vp:
                    pat = vp()
                    if pat and not getattr(pat, "IsReadOnly", False):
                        pat.SetValue(payload)
                        ok = True
            except Exception as exc:  # noqa: BLE001
                logger.debug("SetValue failed for [%d]: %s", info.element_id, exc)

        if not ok:
            method = "keyboard"
            cx, cy = info.center
            click_res = default_input_controller.mouse_click(cx, cy, button="left", clicks=1)
            if click_res.get("success"):
                if clear_first:
                    default_input_controller.hotkey(["ctrl", "a"])
                type_res = default_input_controller.type_text(payload)
                ok = bool(type_res.get("success"))

        if ok and press_enter:
            default_input_controller.press_key("enter")

        shown = "[REDACTED]" if info.is_password else f"{len(payload)} char{'s' if len(payload) != 1 else ''}"
        return {
            "success": ok,
            "action": "type_into_element",
            "element_id": info.element_id,
            "name": info.name,
            "method": method,
            "redacted": info.is_password,
            "message": (
                f"Typed {shown} into [{info.element_id}] '{info.name}' via {method}."
                if ok
                else f"Failed to type into [{info.element_id}] '{info.name}'."
            ),
        }

    def set_toggle(
        self,
        *,
        element_id: int | None = None,
        name: str | None = None,
        state: bool | None = None,
    ) -> dict[str, Any]:
        """Toggle or explicitly set a CheckBox/Switch element."""
        info, ctrl = self._find_cached(element_id=element_id, name=name)
        if info is None:
            label = f"#{element_id}" if element_id is not None else (name or "toggle")
            return {
                "success": False,
                "action": "set_toggle",
                "error": "element_not_found",
                "message": f"Could not find toggle element '{label}'. Run inspect_ui first.",
            }

        ok = False
        new_state: str | None = info.toggle_state
        if ctrl is not None:
            try:
                tp = getattr(ctrl, "GetTogglePattern", None)
                if tp:
                    pat = tp()
                    if pat:
                        cur = int(pat.ToggleState)
                        if state is None or (bool(state) != (cur == 1)):
                            pat.Toggle()
                        new_state = {0: "off", 1: "on", 2: "indeterminate"}.get(int(pat.ToggleState), "unknown")
                        ok = True
            except Exception as exc:  # noqa: BLE001
                logger.debug("TogglePattern failed for [%d]: %s", info.element_id, exc)

        if not ok:
            res = self.click_element(element_id=info.element_id)
            ok = bool(res.get("success"))
            new_state = "toggled" if ok else info.toggle_state

        return {
            "success": ok,
            "action": "set_toggle",
            "element_id": info.element_id,
            "name": info.name,
            "state": new_state,
            "message": (
                f"Set [{info.element_id}] '{info.name}' to {new_state}."
                if ok
                else f"Failed to toggle [{info.element_id}] '{info.name}'."
            ),
        }

    def read_ui_text(
        self,
        *,
        element_id: int | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Read text/value from an indexed UI element (always redacts password fields)."""
        info, ctrl = self._find_cached(element_id=element_id, name=name)
        if info is None:
            label = f"#{element_id}" if element_id is not None else (name or "element")
            return {
                "success": False,
                "action": "read_ui_text",
                "error": "element_not_found",
                "message": f"Could not find UI element '{label}'. Run inspect_ui first.",
            }
        if info.is_password:
            return {
                "success": True,
                "action": "read_ui_text",
                "element_id": info.element_id,
                "name": info.name,
                "redacted": True,
                "text": "[REDACTED]",
                "message": f"[{info.element_id}] '{info.name}' is a password field; its value is redacted.",
            }

        val = self._safe_value(ctrl, False) if ctrl is not None else info.value
        text = val if val is not None else info.name
        return {
            "success": True,
            "action": "read_ui_text",
            "element_id": info.element_id,
            "name": info.name,
            "redacted": False,
            "text": text,
            "message": f"[{info.element_id}] '{info.name}': {text[:200]}",
        }


default_accessibility_provider = WindowsUIAProvider()

__all__ = [
    "AccessibilityProvider",
    "UIElementInfo",
    "WindowsUIAProvider",
    "compute_ui_tree_hash",
    "default_accessibility_provider",
    "is_sensitive_control",
]
