"""Skydive-Grade Live Control Coordinator (Do vs. Teach, Speed, Privacy & Undo).

Enforces:
- ``teach`` mode is strictly read-only: mutating tools are blocked and converted
  into visual highlight/callout instructions with zero clicks or keystrokes.
- Speed presets (``careful`` | ``normal`` | ``fast``) govern pre-action dwell.
- Bounded undo stack records ``undo_hint`` dicts returned by reversible Phase A tools.
- Physical override pauses cleanly with instant status reporting.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from app.desktop.human_override import HumanOverrideMonitor, default_human_override
from app.desktop.overlay import GhostCursorOverlay, default_overlay
from app.desktop.sensitive_guard import PRIVACY_MODES

ControlMode = Literal["do", "teach"]
ControlSpeed = Literal["careful", "normal", "fast"]
PrivacyMode = Literal["local_only", "hybrid", "cloud_fast"]

SPEED_DWELL_SECONDS: dict[ControlSpeed, float] = {
    "careful": 0.45,
    "normal": 0.12,
    "fast": 0.02,
}

# Only read-only observation/inspection tools may execute directly in Teach Mode.
READ_ONLY_TEACH_TOOLS = frozenset({
    "inspect_ui",
    "read_ui_text",
    "capture_screen_frame",
    "describe_screen",
    "extract_page_items",
    "list_windows",
    "list_directory",
    "count_directory_items",
    "search_files",
    "get_system_status",
    "get_volume",
    "clipboard_read",
})


@dataclass
class ControlPreferences:
    """Per-session live computer-control preferences."""

    mode: ControlMode = "do"
    speed: ControlSpeed = "normal"
    privacy_mode: PrivacyMode = "hybrid"
    preview_enabled: bool = False

    def update(self, updates: dict[str, Any]) -> ControlPreferences:
        if "mode" in updates and str(updates["mode"]).lower() in {"do", "teach"}:
            self.mode = str(updates["mode"]).lower()  # type: ignore[assignment]
        if "speed" in updates and str(updates["speed"]).lower() in SPEED_DWELL_SECONDS:
            self.speed = str(updates["speed"]).lower()  # type: ignore[assignment]
        if "privacy_mode" in updates and str(updates["privacy_mode"]).lower() in PRIVACY_MODES:
            self.privacy_mode = str(updates["privacy_mode"]).lower()  # type: ignore[assignment]
        if "preview_enabled" in updates:
            self.preview_enabled = bool(updates["preview_enabled"])
        return self

    @property
    def dwell_seconds(self) -> float:
        return SPEED_DWELL_SECONDS.get(self.speed, 0.12)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "speed": self.speed,
            "privacy_mode": self.privacy_mode,
            "preview_enabled": self.preview_enabled,
            "dwell_seconds": self.dwell_seconds,
        }


@dataclass
class UndoEntry:
    """Single reversible action stored for one-click Undo."""

    tool: str
    arguments: dict[str, Any]
    description: str


@dataclass
class LiveControlCoordinator:
    """Session-scoped coordinator uniting preferences, override, overlay, and undo."""

    preferences: ControlPreferences = field(default_factory=ControlPreferences)
    override_monitor: HumanOverrideMonitor = field(default_factory=lambda: default_human_override)
    overlay: GhostCursorOverlay = field(default_factory=lambda: default_overlay)
    _undo_stack: list[UndoEntry] = field(default_factory=list)
    _max_undo: int = 20

    def is_tool_allowed_in_current_mode(self, tool_name: str) -> bool:
        """Enforce zero side effects while in Teach Mode."""
        if self.preferences.mode != "teach":
            return True
        return tool_name in READ_ONLY_TEACH_TOOLS

    def record_undo(self, result: dict[str, Any], *, description: str = "") -> UndoEntry | None:
        """Push an ``undo_hint`` from a reversible tool result onto the undo stack."""
        hint = result.get("undo_hint")
        if not isinstance(hint, dict) or not hint.get("tool"):
            return None
        entry = UndoEntry(
            tool=str(hint["tool"]),
            arguments=dict(hint.get("arguments") or {}),
            description=description or str(result.get("message") or hint["tool"]),
        )
        self._undo_stack.append(entry)
        if len(self._undo_stack) > self._max_undo:
            self._undo_stack = self._undo_stack[-self._max_undo:]
        return entry

    def peek_undo(self) -> UndoEntry | None:
        return self._undo_stack[-1] if self._undo_stack else None

    def pop_undo(self) -> UndoEntry | None:
        return self._undo_stack.pop() if self._undo_stack else None

    def clear_undo(self) -> None:
        self._undo_stack.clear()

    def build_teach_guidance(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        element_rect: list[int] | None = None,
    ) -> dict[str, Any]:
        """Highlight the target control without executing any click or keystroke."""
        label = (
            arguments.get("name")
            or arguments.get("window")
            or arguments.get("path")
            or arguments.get("application")
            or tool_name.replace("_", " ")
        )
        overlay_ev: dict[str, Any] | None = None
        if element_rect and len(element_rect) == 4:
            overlay_ev = self.overlay.highlight_rect(
                element_rect[0],
                element_rect[1],
                element_rect[2],
                element_rect[3],
                label=f"Try: {label}",
                mode="teach",
            )
        elif arguments.get("x") is not None and arguments.get("y") is not None:
            overlay_ev = self.overlay.show_cursor(
                int(arguments["x"]),
                int(arguments["y"]),
                label=f"Try: {label}",
                mode="teach",
            )

        return {
            "success": True,
            "action": tool_name,
            "teach_mode": True,
            "executed": False,
            "cursor_target": overlay_ev,
            "message": f"Teach Mode: I highlighted '{label}' instead of running '{tool_name}'. You're in full control.",
        }

    def status_snapshot(self) -> dict[str, Any]:
        undo = self.peek_undo()
        return {
            "preferences": self.preferences.to_dict(),
            "override": self.override_monitor.status(),
            "cursor_target": self.overlay.current_target,
            "undo_available": (
                {"tool": undo.tool, "description": undo.description} if undo else None
            ),
        }


__all__ = [
    "ControlMode",
    "ControlPreferences",
    "ControlSpeed",
    "LiveControlCoordinator",
    "PrivacyMode",
    "READ_ONLY_TEACH_TOOLS",
    "SPEED_DWELL_SECONDS",
    "UndoEntry",
]
