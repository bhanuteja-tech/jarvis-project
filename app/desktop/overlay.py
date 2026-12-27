"""Click-through Desktop Ghost Cursor & Teach-Mode Highlight Overlay.

Uses lightweight stdlib ``tkinter`` with Win32 ``WS_EX_LAYERED | WS_EX_TRANSPARENT |
WS_EX_TOPMOST`` flags when enabled on Windows so overlays never steal focus or block
mouse clicks. Runs safely in headless/record-only mode for tests, CI, and non-Windows.
"""

from __future__ import annotations

import logging
import platform
import queue
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

IS_WINDOWS = platform.system().lower() == "windows"


class GhostCursorOverlay:
    """Visual cursor target and Teach-Mode bounding-box callout overlay."""

    def __init__(self, *, enable_gui: bool = False) -> None:
        self._enable_gui = bool(enable_gui and IS_WINDOWS)
        self._lock = threading.Lock()
        self._history: list[dict[str, Any]] = []
        self._current_target: dict[str, Any] | None = None
        self._cmd_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._gui_thread: threading.Thread | None = None

    @property
    def current_target(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._current_target) if self._current_target else None

    def get_history(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._history)

    def _record(self, payload: dict[str, Any]) -> dict[str, Any]:
        entry = {**payload, "ts": time.time()}
        with self._lock:
            self._current_target = None if payload.get("kind") == "clear" else entry
            self._history.append(entry)
            if len(self._history) > 50:
                self._history = self._history[-50:]
        if self._enable_gui:
            self._ensure_gui_thread()
            self._cmd_queue.put(entry)
        return entry

    def show_cursor(
        self,
        x: int,
        y: int,
        *,
        label: str = "",
        mode: str = "do",
        color: str | None = None,
    ) -> dict[str, Any]:
        """Show a subtle animated cursor indicator at ``(x, y)``."""
        col = color or ("#00D2FF" if mode == "teach" else "#F59E0B")
        return self._record({
            "kind": "cursor",
            "x": int(x),
            "y": int(y),
            "label": str(label or "")[:80],
            "mode": mode,
            "color": col,
        })

    def highlight_rect(
        self,
        left: int,
        top: int,
        right: int,
        bottom: int,
        *,
        label: str = "",
        mode: str = "teach",
        color: str = "#00D2FF",
    ) -> dict[str, Any]:
        """Draw a glowing bounding-box highlight around a target UI element (Teach Mode)."""
        return self._record({
            "kind": "highlight",
            "rect": [int(left), int(top), int(right), int(bottom)],
            "x": (int(left) + int(right)) // 2,
            "y": (int(top) + int(bottom)) // 2,
            "label": str(label or "")[:100],
            "mode": mode,
            "color": color,
        })

    def clear(self) -> dict[str, Any]:
        """Clear and hide any active cursor or Teach-Mode highlight."""
        return self._record({"kind": "clear"})

    def _ensure_gui_thread(self) -> None:
        if self._gui_thread is not None and self._gui_thread.is_alive():
            return
        self._gui_thread = threading.Thread(target=self._run_tk_loop, daemon=True)
        self._gui_thread.start()

    def _run_tk_loop(self) -> None:  # pragma: no cover - requires interactive Windows desktop
        try:
            import ctypes
            import tkinter as tk

            root = tk.Tk()
            root.overrideredirect(True)
            root.attributes("-topmost", True)
            transparent_key = "#010203"
            root.configure(bg=transparent_key)
            root.attributes("-transparentcolor", transparent_key)
            sw = root.winfo_screenwidth()
            sh = root.winfo_screenheight()
            root.geometry(f"{sw}x{sh}+0+0")

            canvas = tk.Canvas(root, width=sw, height=sh, bg=transparent_key, highlightthickness=0)
            canvas.pack(fill="both", expand=True)
            root.update_idletasks()

            # Make window click-through so human mouse clicks pass straight to underlying apps.
            hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
            GWL_EXSTYLE = -20
            WS_EX_LAYERED = 0x00080000
            WS_EX_TRANSPARENT = 0x00000020
            WS_EX_TOOLWINDOW = 0x00000080
            cur_style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            ctypes.windll.user32.SetWindowLongW(
                hwnd, GWL_EXSTYLE, cur_style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW
            )

            def _poll() -> None:
                try:
                    while True:
                        cmd = self._cmd_queue.get_nowait()
                        canvas.delete("all")
                        kind = cmd.get("kind")
                        color = cmd.get("color", "#00D2FF")
                        label = cmd.get("label", "")
                        if kind == "cursor":
                            x, y = cmd["x"], cmd["y"]
                            canvas.create_oval(x - 14, y - 14, x + 14, y + 14, outline=color, width=3)
                            canvas.create_oval(x - 4, y - 4, x + 4, y + 4, fill=color, outline="")
                            if label:
                                canvas.create_text(x + 20, y, text=label, fill=color, anchor="w", font=("Segoe UI", 10, "bold"))
                        elif kind == "highlight":
                            x1, y1, x2, y2 = cmd["rect"]
                            canvas.create_rectangle(x1 - 3, y1 - 3, x2 + 3, y2 + 3, outline=color, width=3)
                            if label:
                                canvas.create_text(x1, max(12, y1 - 14), text=label, fill=color, anchor="w", font=("Segoe UI", 10, "bold"))
                except queue.Empty:
                    pass
                root.after(40, _poll)

            root.after(40, _poll)
            root.mainloop()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Overlay GUI thread unavailable: %s", exc)


default_overlay = GhostCursorOverlay(enable_gui=False)

__all__ = ["GhostCursorOverlay", "default_overlay"]
