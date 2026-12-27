"""Physical Mouse/Keyboard Override Kill-Switch (Human Always Wins).

Monitors genuine user input passively using ``pynput`` (filtering out Jarvis's
own Win32 ``SendInput`` events tagged with ``JARVIS_EVENT_MAGIC``). Any real
mouse movement exceeding ``move_threshold_px``, click, or key press pauses the
running agent task instantaneously (target ``<50ms``).
"""

from __future__ import annotations

import logging
import math
import platform
import threading
import time
from collections.abc import Callable
from typing import Any

from app.desktop.os_backend import JARVIS_EVENT_MAGIC

logger = logging.getLogger(__name__)

IS_WINDOWS = platform.system().lower() == "windows"


class HumanOverrideMonitor:
    """Thread-safe physical-input monitor that yields control back to the user."""

    def __init__(
        self,
        *,
        move_threshold_px: float = 12.0,
        on_override: Callable[[str], None] | None = None,
    ) -> None:
        self._move_threshold_px = max(2.0, float(move_threshold_px))
        self._on_override = on_override
        self._lock = threading.Lock()
        self._armed = False
        self._paused = False
        self._pause_reason = ""
        self._paused_at: float | None = None
        self._anchor_pos: tuple[float, float] | None = None
        self._mouse_listener: Any = None
        self._key_listener: Any = None
        self._last_event_injected = False

    @property
    def is_armed(self) -> bool:
        with self._lock:
            return self._armed

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def pause_reason(self) -> str:
        with self._lock:
            return self._pause_reason

    @property
    def paused_at(self) -> float | None:
        with self._lock:
            return self._paused_at

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "armed": self._armed,
                "paused": self._paused,
                "reason": self._pause_reason,
                "paused_at": self._paused_at,
                "listeners_active": self._mouse_listener is not None or self._key_listener is not None,
            }

    def set_callback(self, on_override: Callable[[str], None] | None) -> None:
        with self._lock:
            self._on_override = on_override

    def _trigger_pause(self, reason: str) -> bool:
        cb: Callable[[str], None] | None = None
        with self._lock:
            if not self._armed or self._paused:
                return False
            self._paused = True
            self._pause_reason = reason
            self._paused_at = time.time()
            cb = self._on_override
        logger.info("Human override triggered: %s", reason)
        if cb is not None:
            try:
                cb(reason)
            except Exception as exc:  # noqa: BLE001
                logger.warning("on_override callback error: %s", exc)
        return True

    def pause_manually(self, reason: str = "Paused by user request.") -> bool:
        """Pause immediately regardless of hardware listeners."""
        cb: Callable[[str], None] | None = None
        with self._lock:
            if self._paused:
                return False
            self._paused = True
            self._pause_reason = reason
            self._paused_at = time.time()
            cb = self._on_override
        if cb is not None:
            try:
                cb(reason)
            except Exception as exc:  # noqa: BLE001
                logger.warning("on_override callback error: %s", exc)
        return True

    def resume(self) -> None:
        """Clear pause state and reset mouse displacement anchor."""
        with self._lock:
            self._paused = False
            self._pause_reason = ""
            self._paused_at = None
            self._anchor_pos = None

    def process_mouse_move(self, x: float, y: float, *, injected: bool = False) -> bool:
        """Evaluate a mouse movement sample; returns True if it triggered a pause."""
        if injected:
            # Update anchor to agent's own cursor position so the next real human
            # nudge from that spot is measured accurately.
            with self._lock:
                self._anchor_pos = (float(x), float(y))
            return False

        with self._lock:
            if not self._armed or self._paused:
                return False
            if self._anchor_pos is None:
                self._anchor_pos = (float(x), float(y))
                return False
            dx = float(x) - self._anchor_pos[0]
            dy = float(y) - self._anchor_pos[1]
            dist = math.hypot(dx, dy)
        if dist > self._move_threshold_px:
            return self._trigger_pause(f"Physical mouse movement detected ({dist:.0f}px).")
        return False

    def process_mouse_click(self, button: str = "left", pressed: bool = True, *, injected: bool = False) -> bool:
        """Evaluate a mouse click; returns True if it triggered a pause."""
        if injected or not pressed:
            return False
        return self._trigger_pause(f"Physical mouse click detected ({button}).")

    def process_key_event(self, key: str = "", *, injected: bool = False) -> bool:
        """Evaluate a keyboard press; returns True if it triggered a pause."""
        if injected:
            return False
        label = f" ({key})" if key else ""
        return self._trigger_pause(f"Physical key press detected{label}.")

    def arm(self, *, start_os_listeners: bool = False) -> None:
        """Arm the override monitor for an active task."""
        with self._lock:
            self._armed = True
            self._paused = False
            self._pause_reason = ""
            self._paused_at = None
            self._anchor_pos = None
        if start_os_listeners:
            self._start_listeners()

    def disarm(self) -> None:
        """Disarm the monitor and stop any background OS listeners."""
        with self._lock:
            self._armed = False
            self._anchor_pos = None
        self._stop_listeners()

    def _start_listeners(self) -> None:
        if self._mouse_listener is not None or self._key_listener is not None:
            return
        try:
            from pynput import keyboard, mouse  # type: ignore[import-untyped]
        except Exception as exc:  # noqa: BLE001
            logger.debug("pynput unavailable; manual override only: %s", exc)
            return

        def _is_jarvis_win32(msg: Any, data: Any) -> bool:
            if not IS_WINDOWS or data is None:
                return False
            try:
                extra = getattr(data, "dwExtraInfo", 0)
                return int(extra) == JARVIS_EVENT_MAGIC
            except Exception:  # noqa: BLE001
                return False

        def _mouse_filter(msg: Any, data: Any) -> bool:
            self._last_event_injected = _is_jarvis_win32(msg, data)
            return True

        def _key_filter(msg: Any, data: Any) -> bool:
            self._last_event_injected = _is_jarvis_win32(msg, data)
            return True

        def _on_move(x: float, y: float) -> None:
            self.process_mouse_move(x, y, injected=self._last_event_injected)

        def _on_click(x: float, y: float, button: Any, pressed: bool) -> None:
            self.process_mouse_click(str(button), pressed, injected=self._last_event_injected)

        def _on_press(key: Any) -> None:
            self.process_key_event(str(key), injected=self._last_event_injected)

        try:
            m_kwargs: dict[str, Any] = {"on_move": _on_move, "on_click": _on_click}
            k_kwargs: dict[str, Any] = {"on_press": _on_press}
            if IS_WINDOWS:
                m_kwargs["win32_event_filter"] = _mouse_filter
                k_kwargs["win32_event_filter"] = _key_filter
            self._mouse_listener = mouse.Listener(**m_kwargs)
            self._key_listener = keyboard.Listener(**k_kwargs)
            self._mouse_listener.daemon = True
            self._key_listener.daemon = True
            self._mouse_listener.start()
            self._key_listener.start()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not start pynput listeners: %s", exc)
            self._stop_listeners()

    def _stop_listeners(self) -> None:
        for attr in ("_mouse_listener", "_key_listener"):
            listener = getattr(self, attr, None)
            if listener is not None:
                try:
                    listener.stop()
                except Exception:  # noqa: BLE001
                    pass
                setattr(self, attr, None)


default_human_override = HumanOverrideMonitor()

__all__ = ["HumanOverrideMonitor", "default_human_override"]
