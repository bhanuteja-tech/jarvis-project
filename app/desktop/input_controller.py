"""DPI-aware mouse, keyboard, and hotkey controller with injected-event tagging.

Uses Win32 ``SendInput`` via ``ctypes`` on Windows (zero extra dependencies) and
stamps every synthesized event with ``JARVIS_EVENT_MAGIC`` in ``dwExtraInfo`` so
Phase D's physical-override listener can distinguish Jarvis input from human input.
Degrades cleanly with typed error responses on non-Windows environments.
"""

from __future__ import annotations

import ctypes
import logging
import platform
import time
from typing import Any

from app.desktop.os_backend import (
    JARVIS_EVENT_MAGIC,
    MonitorInfo,
    normalize_to_pixels,
    pixels_to_absolute_sendinput,
)
from app.desktop.window_controller import WindowController, default_window_controller

logger = logging.getLogger(__name__)

IS_WINDOWS = platform.system().lower() == "windows"

# Win32 input constants
_INPUT_MOUSE = 0
_INPUT_KEYBOARD = 1

_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_MIDDLEDOWN = 0x0020
_MOUSEEVENTF_MIDDLEUP = 0x0040
_MOUSEEVENTF_WHEEL = 0x0800
_MOUSEEVENTF_HWHEEL = 0x1000
_MOUSEEVENTF_VIRTUALDESK = 0x4000
_MOUSEEVENTF_ABSOLUTE = 0x8000

_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004

_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79

_WHEEL_DELTA = 120

# Blocked dangerous hotkey combos (normalized sorted tuples).
BLOCKED_HOTKEYS: set[frozenset[str]] = {
    frozenset({"ctrl", "alt", "delete"}),
    frozenset({"ctrl", "alt", "del"}),
}

# Combos that require explicit user confirmation in SemanticFirewall.
CONFIRM_HOTKEYS: set[frozenset[str]] = {
    frozenset({"alt", "f4"}),
    frozenset({"win", "l"}),
    frozenset({"ctrl", "shift", "q"}),
}

# Canonical key name -> Win32 virtual-key code map.
_VK_MAP: dict[str, int] = {
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "meta": 0x5B,
    "super": 0x5B,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "capslock": 0x14,
    "printscreen": 0x2C,
    "volumeup": 0xAF,
    "volumedown": 0xAE,
    "volumemute": 0xAD,
    "playpause": 0xB3,
    "nexttrack": 0xB0,
    "prevtrack": 0xB1,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
    **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)},
    **{str(d): 0x30 + d for d in range(10)},
    "-": 0xBD,
    "=": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    "\\": 0xDC,
    "`": 0xC0,
}

_MODIFIER_ALIASES = {
    "control": "ctrl",
    "meta": "win",
    "super": "win",
    "menu": "alt",
    "del": "delete",
    "escape": "esc",
    "return": "enter",
}


def normalize_hotkey_names(keys: list[str]) -> list[str]:
    """Normalize key names for consistent validation and dispatch."""
    out: list[str] = []
    for k in keys:
        norm = str(k or "").strip().lower()
        if not norm:
            continue
        out.append(_MODIFIER_ALIASES.get(norm, norm))
    return out


def is_blocked_hotkey(keys: list[str]) -> bool:
    """Return True if the hotkey combo is unconditionally forbidden."""
    return frozenset(normalize_hotkey_names(keys)) in BLOCKED_HOTKEYS


def hotkey_requires_confirmation(keys: list[str]) -> bool:
    """Return True if the hotkey combo requires explicit user approval."""
    return frozenset(normalize_hotkey_names(keys)) in CONFIRM_HOTKEYS


if IS_WINDOWS:
    _ULONG_PTR = ctypes.c_size_t

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long),
            ("dy", ctypes.c_long),
            ("mouseData", ctypes.c_ulong),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", _ULONG_PTR),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", ctypes.c_ushort),
            ("wScan", ctypes.c_ushort),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", _ULONG_PTR),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", ctypes.c_ulong),
            ("wParamL", ctypes.c_short),
            ("wParamH", ctypes.c_ushort),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [
            ("mi", _MOUSEINPUT),
            ("ki", _KEYBDINPUT),
            ("hi", _HARDWAREINPUT),
        ]

    class _INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [
            ("type", ctypes.c_ulong),
            ("u", _INPUT_UNION),
        ]

    _user32 = ctypes.windll.user32
else:
    _user32 = None


class InputController:
    """Safe, DPI-aware mouse and keyboard controller."""

    def __init__(self, window_controller: WindowController | None = None) -> None:
        self.window_controller = window_controller or default_window_controller
        self._cancel_check: Any = None

    def set_cancel_check(self, fn: Any) -> None:
        """Install a callable returning True when physical override/cancel fires."""
        self._cancel_check = fn

    def _is_cancelled(self) -> bool:
        try:
            return bool(self._cancel_check and self._cancel_check())
        except Exception:  # noqa: BLE001
            return False

    def _resolve_target(
        self,
        x: float,
        y: float,
        *,
        normalized: bool = False,
        monitor_index: int = 0,
    ) -> tuple[int, int]:
        if not normalized:
            return int(round(x)), int(round(y))
        monitors = self.window_controller.get_monitors()
        mon = (
            monitors[monitor_index]
            if 0 <= monitor_index < len(monitors)
            else (
                monitors[0]
                if monitors
                else MonitorInfo(0, 0, 0, 1920, 1080, 0, 0, 1920, 1040, True, 1.0)
            )
        )
        return normalize_to_pixels(x, y, mon)

    def _virtual_bounds(self) -> tuple[int, int, int, int]:
        if not IS_WINDOWS or _user32 is None:
            return 0, 0, 1920, 1080
        vx = int(_user32.GetSystemMetrics(_SM_XVIRTUALSCREEN))
        vy = int(_user32.GetSystemMetrics(_SM_YVIRTUALSCREEN))
        vw = int(_user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN)) or 1920
        vh = int(_user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN)) or 1080
        return vx, vy, vw, vh

    def _send_inputs(self, items: list[Any]) -> bool:
        if not IS_WINDOWS or _user32 is None or not items:
            return False
        arr = (_INPUT * len(items))(*items)
        sent = _user32.SendInput(len(items), arr, ctypes.sizeof(_INPUT))
        return int(sent) == len(items)

    def _mouse_event(self, flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> Any:
        inp = _INPUT()
        inp.type = _INPUT_MOUSE
        inp.mi = _MOUSEINPUT(dx=dx, dy=dy, mouseData=data, dwFlags=flags, time=0, dwExtraInfo=JARVIS_EVENT_MAGIC)
        return inp

    def _key_event(self, vk: int = 0, scan: int = 0, flags: int = 0) -> Any:
        inp = _INPUT()
        inp.type = _INPUT_KEYBOARD
        inp.ki = _KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=JARVIS_EVENT_MAGIC)
        return inp

    def get_cursor_position(self) -> dict[str, int]:
        """Return current cursor position in physical virtual-desktop pixels."""
        if not IS_WINDOWS or _user32 is None:
            return {"x": 0, "y": 0}

        class _POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        pt = _POINT()
        if _user32.GetCursorPos(ctypes.byref(pt)):
            return {"x": int(pt.x), "y": int(pt.y)}
        return {"x": 0, "y": 0}

    def mouse_move(
        self,
        x: float,
        y: float,
        *,
        normalized: bool = False,
        monitor_index: int = 0,
    ) -> dict[str, Any]:
        """Move the mouse cursor to ``(x, y)`` using tagged Win32 ``SendInput``."""
        if self._is_cancelled():
            return {"success": False, "action": "mouse_move", "cancelled": True, "message": "Cancelled by user override."}
        if not IS_WINDOWS or _user32 is None:
            return {"success": False, "action": "mouse_move", "error": "unsupported_platform", "message": "Mouse control requires Windows."}
        px, py = self._resolve_target(x, y, normalized=normalized, monitor_index=monitor_index)
        vx, vy, vw, vh = self._virtual_bounds()
        ax, ay = pixels_to_absolute_sendinput(px, py, vx, vy, vw, vh)
        ok = self._send_inputs([
            self._mouse_event(_MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK, ax, ay)
        ])
        return {
            "success": ok,
            "action": "mouse_move",
            "x": px,
            "y": py,
            "message": f"Moved cursor to ({px}, {py})." if ok else "Failed to move cursor.",
        }

    def mouse_click(
        self,
        x: float | None = None,
        y: float | None = None,
        *,
        button: str = "left",
        clicks: int = 1,
        normalized: bool = False,
        monitor_index: int = 0,
    ) -> dict[str, Any]:
        """Click mouse button (left/right/middle) at optional ``(x, y)`` coordinates."""
        if self._is_cancelled():
            return {"success": False, "action": "mouse_click", "cancelled": True, "message": "Cancelled by user override."}
        if not IS_WINDOWS or _user32 is None:
            return {"success": False, "action": "mouse_click", "error": "unsupported_platform", "message": "Mouse control requires Windows."}

        btn = button.lower().strip()
        if btn == "right":
            down, up = _MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP
        elif btn == "middle":
            down, up = _MOUSEEVENTF_MIDDLEDOWN, _MOUSEEVENTF_MIDDLEUP
        else:
            btn = "left"
            down, up = _MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP

        px = py = None
        if x is not None and y is not None:
            move_res = self.mouse_move(x, y, normalized=normalized, monitor_index=monitor_index)
            if not move_res.get("success"):
                return {**move_res, "action": "mouse_click"}
            px, py = move_res["x"], move_res["y"]
            time.sleep(0.02)

        count = max(1, min(3, int(clicks)))
        ok = True
        for i in range(count):
            if self._is_cancelled():
                return {"success": False, "action": "mouse_click", "cancelled": True, "message": "Cancelled by user override."}
            ok = self._send_inputs([self._mouse_event(down), self._mouse_event(up)]) and ok
            if i < count - 1:
                time.sleep(0.05)

        loc = f" at ({px}, {py})" if px is not None else ""
        return {
            "success": ok,
            "action": "mouse_click",
            "button": btn,
            "clicks": count,
            "x": px,
            "y": py,
            "message": f"Clicked {btn} button ({count}x){loc}." if ok else "Mouse click failed.",
        }

    def mouse_drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        *,
        button: str = "left",
        steps: int = 10,
        normalized: bool = False,
        monitor_index: int = 0,
    ) -> dict[str, Any]:
        """Drag mouse smoothly from ``(x1, y1)`` to ``(x2, y2)``."""
        if self._is_cancelled():
            return {"success": False, "action": "mouse_drag", "cancelled": True, "message": "Cancelled by user override."}
        if not IS_WINDOWS or _user32 is None:
            return {"success": False, "action": "mouse_drag", "error": "unsupported_platform", "message": "Mouse control requires Windows."}

        sx, sy = self._resolve_target(x1, y1, normalized=normalized, monitor_index=monitor_index)
        ex, ey = self._resolve_target(x2, y2, normalized=normalized, monitor_index=monitor_index)
        vx, vy, vw, vh = self._virtual_bounds()

        btn = button.lower().strip()
        down, up = (
            (_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP)
            if btn == "right"
            else (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP)
        )

        ax1, ay1 = pixels_to_absolute_sendinput(sx, sy, vx, vy, vw, vh)
        self._send_inputs([
            self._mouse_event(_MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK, ax1, ay1),
            self._mouse_event(down),
        ])

        n_steps = max(2, min(40, int(steps)))
        cancelled = False
        try:
            for i in range(1, n_steps + 1):
                if self._is_cancelled():
                    cancelled = True
                    break
                cur_x = round(sx + (ex - sx) * (i / n_steps))
                cur_y = round(sy + (ey - sy) * (i / n_steps))
                ax, ay = pixels_to_absolute_sendinput(cur_x, cur_y, vx, vy, vw, vh)
                self._send_inputs([
                    self._mouse_event(_MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK, ax, ay)
                ])
                time.sleep(0.015)
        finally:
            self._send_inputs([self._mouse_event(up)])

        if cancelled:
            return {"success": False, "action": "mouse_drag", "cancelled": True, "message": "Drag paused by user override."}
        return {
            "success": True,
            "action": "mouse_drag",
            "from": [sx, sy],
            "to": [ex, ey],
            "message": f"Dragged from ({sx}, {sy}) to ({ex}, {ey}).",
        }

    def mouse_scroll(
        self,
        amount: int,
        *,
        x: float | None = None,
        y: float | None = None,
        horizontal: bool = False,
        normalized: bool = False,
        monitor_index: int = 0,
    ) -> dict[str, Any]:
        """Scroll vertically (positive = up, negative = down) or horizontally."""
        if self._is_cancelled():
            return {"success": False, "action": "mouse_scroll", "cancelled": True, "message": "Cancelled by user override."}
        if not IS_WINDOWS or _user32 is None:
            return {"success": False, "action": "mouse_scroll", "error": "unsupported_platform", "message": "Mouse control requires Windows."}

        if x is not None and y is not None:
            self.mouse_move(x, y, normalized=normalized, monitor_index=monitor_index)

        clamped = max(-20, min(20, int(amount)))
        flag = _MOUSEEVENTF_HWHEEL if horizontal else _MOUSEEVENTF_WHEEL
        delta = clamped * _WHEEL_DELTA
        ok = self._send_inputs([self._mouse_event(flag, data=delta & 0xFFFFFFFF)])
        direction = ("right" if clamped > 0 else "left") if horizontal else ("up" if clamped > 0 else "down")
        return {
            "success": ok,
            "action": "mouse_scroll",
            "amount": clamped,
            "horizontal": horizontal,
            "message": f"Scrolled {direction} ({abs(clamped)} step{'s' if abs(clamped) != 1 else ''}).",
        }

    def type_text(self, text: str, *, max_length: int = 2000) -> dict[str, Any]:
        """Type Unicode text into the active focused control via ``KEYEVENTF_UNICODE``."""
        if self._is_cancelled():
            return {"success": False, "action": "type_text", "cancelled": True, "message": "Cancelled by user override."}
        if not IS_WINDOWS or _user32 is None:
            return {"success": False, "action": "type_text", "error": "unsupported_platform", "message": "Keyboard control requires Windows."}

        payload = str(text or "")
        if not payload:
            return {"success": False, "action": "type_text", "error": "empty_text", "message": "No text provided to type."}
        if len(payload) > max_length:
            return {
                "success": False,
                "action": "type_text",
                "error": "text_too_long",
                "message": f"Refused to type more than {max_length} characters in one action.",
            }

        events: list[Any] = []
        for ch in payload:
            if ch == "\r":
                continue
            if ch == "\n":
                vk = _VK_MAP["enter"]
                events.append(self._key_event(vk=vk, flags=0))
                events.append(self._key_event(vk=vk, flags=_KEYEVENTF_KEYUP))
                continue
            code = ord(ch)
            events.append(self._key_event(scan=code, flags=_KEYEVENTF_UNICODE))
            events.append(self._key_event(scan=code, flags=_KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP))

        # Send in small chunks so physical override cancels quickly.
        chunk_size = 40
        for idx in range(0, len(events), chunk_size):
            if self._is_cancelled():
                return {"success": False, "action": "type_text", "cancelled": True, "message": "Typing stopped by user override."}
            if not self._send_inputs(events[idx : idx + chunk_size]):
                return {"success": False, "action": "type_text", "message": "Failed while sending keyboard input."}

        return {
            "success": True,
            "action": "type_text",
            "length": len(payload),
            "message": f"Typed {len(payload)} character{'s' if len(payload) != 1 else ''}.",
        }

    def press_key(self, key: str) -> dict[str, Any]:
        """Press and release a single key by name."""
        return self.hotkey([key])

    def hotkey(self, keys: list[str]) -> dict[str, Any]:
        """Press and release a key chord (e.g. ``['ctrl', 's']``)."""
        if self._is_cancelled():
            return {"success": False, "action": "hotkey", "cancelled": True, "message": "Cancelled by user override."}

        norm = normalize_hotkey_names(keys)
        if not norm:
            return {"success": False, "action": "hotkey", "error": "empty_hotkey", "message": "No keys provided."}
        if is_blocked_hotkey(norm):
            return {
                "success": False,
                "action": "hotkey",
                "error": "blocked_hotkey",
                "message": f"Hotkey '{'+'.join(norm)}' is blocked for system safety.",
            }
        if not IS_WINDOWS or _user32 is None:
            return {"success": False, "action": "hotkey", "error": "unsupported_platform", "message": "Keyboard control requires Windows."}

        vks: list[int] = []
        for k in norm:
            vk = _VK_MAP.get(k)
            if vk is None:
                return {
                    "success": False,
                    "action": "hotkey",
                    "error": "unknown_key",
                    "message": f"Unknown key name: '{k}'.",
                }
            vks.append(vk)

        events = [self._key_event(vk=vk, flags=0) for vk in vks]
        events.extend(self._key_event(vk=vk, flags=_KEYEVENTF_KEYUP) for vk in reversed(vks))
        ok = self._send_inputs(events)
        combo = "+".join(norm)
        return {
            "success": ok,
            "action": "hotkey",
            "keys": norm,
            "message": f"Pressed {combo}." if ok else f"Failed to press {combo}.",
        }


default_input_controller = InputController()

__all__ = [
    "BLOCKED_HOTKEYS",
    "CONFIRM_HOTKEYS",
    "InputController",
    "default_input_controller",
    "hotkey_requires_confirmation",
    "is_blocked_hotkey",
    "normalize_hotkey_names",
]
