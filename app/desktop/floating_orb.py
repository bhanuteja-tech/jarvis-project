"""Skydive-style always-on-top floating mini orb HUD for JARVIS.

Lightweight native desktop widget (``tkinter`` + ``websockets`` — zero extra
dependencies) that floats at the top of the screen above ALL windows until
the user explicitly exits it:

- Draggable glowing mini orb showing live Jarvis state:
  - Cyan:    Ready
  - Indigo:  Working / Executing
  - Amber:   Awaiting Approval (auto-expands inline Authorize / Decline buttons!)
  - Emerald: Done / Verified
  - Rose:    Error / Safety Stop
- Click the orb to expand/collapse a sleek compact command pill (Enter sends
  immediately to the live ``ws://127.0.0.1:8000/ws/computer`` backend).
- Includes one-click ``Open UI``, ``Stop``, and ``Exit``.

Run standalone:
    python -m app.desktop.floating_orb
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import sys
import threading
import webbrowser
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_WS_URL = "ws://127.0.0.1:8000/ws/computer"
DEFAULT_UI_URL = "http://127.0.0.1:8000/app/computer"

_STATE_COLORS: dict[str, tuple[str, str, str]] = {
    # state -> (outer_ring, inner_core, label)
    "connecting": ("#334155", "#64748b", "Connecting..."),
    "ready": ("#0891b2", "#22d3ee", "Ready"),
    "working": ("#4f46e5", "#818cf8", "Working..."),
    "approval": ("#b45309", "#fbbf24", "Approval needed"),
    "verified": ("#059669", "#34d399", "Done"),
    "error": ("#be123c", "#fb7185", "Stopped"),
}


class _WsBridge:
    """Background thread owning the async WebSocket loop to the Jarvis server."""

    def __init__(
        self,
        ws_url: str,
        incoming: queue.Queue[dict[str, Any]],
    ) -> None:
        self.ws_url = ws_url
        self.incoming = incoming
        self.outgoing: queue.Queue[dict[str, Any]] = queue.Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run_thread, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def send(self, payload: dict[str, Any]) -> None:
        self.outgoing.put(payload)

    def _run_thread(self) -> None:
        asyncio.run(self._loop())

    async def _loop(self) -> None:
        import websockets

        while not self._stop.is_set():
            try:
                self.incoming.put({"_hud": "state", "state": "connecting", "text": "Connecting..."})
                async with websockets.connect(self.ws_url, open_timeout=5, ping_timeout=20) as ws:
                    self.incoming.put({"_hud": "state", "state": "ready", "text": "Jarvis ready"})

                    async def _sender() -> None:
                        while not self._stop.is_set():
                            try:
                                msg = self.outgoing.get_nowait()
                            except queue.Empty:
                                await asyncio.sleep(0.05)
                                continue
                            await ws.send(json.dumps(msg))

                    async def _receiver() -> None:
                        async for raw in ws:
                            try:
                                self.incoming.put(json.loads(raw))
                            except Exception:  # noqa: BLE001
                                continue

                    sender_task = asyncio.create_task(_sender())
                    recv_task = asyncio.create_task(_receiver())
                    done, pending = await asyncio.wait(
                        {sender_task, recv_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for t in pending:
                        t.cancel()
                    for t in done:
                        if not t.cancelled():
                            t.exception()
            except Exception as exc:  # noqa: BLE001
                if self._stop.is_set():
                    break
                self.incoming.put(
                    {"_hud": "state", "state": "error", "text": f"Offline ({exc}) — retrying..."}
                )
                await asyncio.sleep(2.5)


class FloatingOrbHUD:
    """Always-on-top compact glowing orb + expandable command/approval pill."""

    def __init__(
        self,
        *,
        ws_url: str = DEFAULT_WS_URL,
        ui_url: str = DEFAULT_UI_URL,
    ) -> None:
        import tkinter as tk

        self.tk = tk
        self.ws_url = ws_url
        self.ui_url = ui_url
        self.incoming: queue.Queue[dict[str, Any]] = queue.Queue()
        self.bridge = _WsBridge(ws_url, self.incoming)

        self.root = tk.Tk()
        self.root.title("JARVIS Orb")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.94)
        self.root.configure(bg="#090d16")

        self._orb_state = "connecting"
        self._pulse_phase = 0
        self._expanded = False
        self._pending_action_id: str | None = None
        self._drag_origin: tuple[int, int] | None = None
        self._drag_moved = False

        # Position cleanly at top-center of primary screen
        sw = self.root.winfo_screenwidth()
        self._orb_size = 58
        self._x = max(12, (sw - self._orb_size) // 2)
        self._y = 14
        self.root.geometry(f"+{self._x}+{self._y}")

        # Container frame
        self.container = tk.Frame(self.root, bg="#090d16", highlightthickness=1, highlightbackground="#1e293b")
        self.container.pack(fill="both", expand=True)

        # Top row: Mini glowing orb canvas + compact status + quick close
        self.top_row = tk.Frame(self.container, bg="#090d16")
        self.top_row.pack(fill="x", padx=4, pady=4)

        self.canvas = tk.Canvas(
            self.top_row,
            width=48,
            height=48,
            bg="#090d16",
            highlightthickness=0,
            cursor="hand2",
        )
        self.canvas.pack(side="left")
        self._ring_id = self.canvas.create_oval(3, 3, 45, 45, fill="#0891b2", outline="#22d3ee", width=2)
        self._core_id = self.canvas.create_oval(12, 12, 36, 36, fill="#22d3ee", outline="")
        self._shine_id = self.canvas.create_oval(16, 15, 25, 23, fill="#e0f2fe", outline="")

        self.canvas.bind("<ButtonPress-1>", self._on_drag_start)
        self.canvas.bind("<B1-Motion>", self._on_drag_move)
        self.canvas.bind("<ButtonRelease-1>", self._on_orb_release)

        # Expandable panel (hidden until clicked or approval needed)
        self.panel = tk.Frame(self.container, bg="#0f172a", padx=10, pady=8)

        self.header_row = tk.Frame(self.panel, bg="#0f172a")
        self.header_row.pack(fill="x")

        self.status_lbl = tk.Label(
            self.header_row,
            text="JARVIS · Ready",
            fg="#22d3ee",
            bg="#0f172a",
            font=("Segoe UI", 9, "bold"),
        )
        self.status_lbl.pack(side="left")

        btn_exit = tk.Button(
            self.header_row,
            text="Exit",
            command=self.close,
            bg="#1e293b",
            fg="#f87171",
            activebackground="#334155",
            activeforeground="#fca5a5",
            relief="flat",
            font=("Segoe UI", 8),
            padx=6,
            pady=1,
            cursor="hand2",
        )
        btn_exit.pack(side="right", padx=(4, 0))

        btn_ui = tk.Button(
            self.header_row,
            text="Open UI",
            command=lambda: webbrowser.open(self.ui_url),
            bg="#1e293b",
            fg="#cbd5e1",
            activebackground="#334155",
            activeforeground="#f8fafc",
            relief="flat",
            font=("Segoe UI", 8),
            padx=6,
            pady=1,
            cursor="hand2",
        )
        btn_ui.pack(side="right")

        self.msg_lbl = tk.Label(
            self.panel,
            text="Type an instruction and press Enter.",
            fg="#e2e8f0",
            bg="#0f172a",
            font=("Segoe UI", 9),
            wraplength=320,
            justify="left",
            anchor="w",
        )
        self.msg_lbl.pack(fill="x", pady=(6, 6))

        # Inline approval buttons (shown ONLY when action awaits confirmation)
        self.confirm_row = tk.Frame(self.panel, bg="#0f172a")
        self.btn_approve = tk.Button(
            self.confirm_row,
            text="Authorize",
            command=lambda: self._send_confirmation(True),
            bg="#d97706",
            fg="#ffffff",
            activebackground="#f59e0b",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=12,
            pady=3,
            cursor="hand2",
        )
        self.btn_approve.pack(side="left", padx=(0, 6))
        self.btn_decline = tk.Button(
            self.confirm_row,
            text="Decline",
            command=lambda: self._send_confirmation(False),
            bg="#334155",
            fg="#f1f5f9",
            activebackground="#475569",
            relief="flat",
            font=("Segoe UI", 9),
            padx=12,
            pady=3,
            cursor="hand2",
        )
        self.btn_decline.pack(side="left")

        # Input row
        self.input_row = tk.Frame(self.panel, bg="#0f172a")
        self.input_row.pack(fill="x", pady=(4, 0))
        self.entry = tk.Entry(
            self.input_row,
            bg="#1e293b",
            fg="#f8fafc",
            insertbackground="#22d3ee",
            relief="flat",
            font=("Segoe UI", 9),
            width=34,
        )
        self.entry.pack(side="left", fill="x", expand=True, ipady=4, padx=(0, 6))
        self.entry.bind("<Return>", self._on_submit)
        self.entry.bind("<Escape>", lambda _e: self._set_expanded(False))

        btn_send = tk.Button(
            self.input_row,
            text="Run",
            command=self._on_submit,
            bg="#0891b2",
            fg="#ffffff",
            activebackground="#06b6d4",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=2,
            cursor="hand2",
        )
        btn_send.pack(side="right")

        self._set_orb_state("connecting", "Connecting to Jarvis...")
        self.bridge.start()
        self._tick()

    def _on_drag_start(self, event: Any) -> None:
        self._drag_origin = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())
        self._drag_moved = False

    def _on_drag_move(self, event: Any) -> None:
        if self._drag_origin is None:
            return
        nx = event.x_root - self._drag_origin[0]
        ny = event.y_root - self._drag_origin[1]
        if abs(nx - self.root.winfo_x()) > 3 or abs(ny - self.root.winfo_y()) > 3:
            self._drag_moved = True
        self.root.geometry(f"+{nx}+{ny}")

    def _on_orb_release(self, _event: Any) -> None:
        if not self._drag_moved:
            self._set_expanded(not self._expanded)
        self._drag_origin = None

    def _set_expanded(self, expanded: bool) -> None:
        self._expanded = expanded
        if expanded:
            self.panel.pack(side="left", fill="both", expand=True)
            self.root.after(40, lambda: self.entry.focus_set())
        else:
            self.panel.pack_forget()
        self.root.update_idletasks()

    def _set_orb_state(self, state: str, text: str | None = None) -> None:
        self._orb_state = state if state in _STATE_COLORS else "ready"
        outer, inner, label = _STATE_COLORS[self._orb_state]
        self.canvas.itemconfig(self._ring_id, fill="#0f172a", outline=outer)
        self.canvas.itemconfig(self._core_id, fill=inner)
        self.status_lbl.config(text=f"JARVIS · {label}", fg=inner)
        if text is not None:
            self.msg_lbl.config(text=text[:240])
        if self._orb_state == "approval":
            self.confirm_row.pack(fill="x", pady=(0, 6), before=self.input_row)
            if not self._expanded:
                self._set_expanded(True)
        else:
            self.confirm_row.pack_forget()

    def _on_submit(self, _event: Any = None) -> None:
        text = self.entry.get().strip()
        if not text:
            return
        if text.lower() in {"exit", "quit", "exit jarvis", "close orb"}:
            self.close()
            return
        self.entry.delete(0, "end")
        self._set_orb_state("working", f"Running: {text}")
        self.bridge.send({"type": "chat", "text": text, "mode": "computer"})

    def _send_confirmation(self, approved: bool) -> None:
        aid = self._pending_action_id
        self._pending_action_id = None
        self._set_orb_state("working", "Executing..." if approved else "Cancelling...")
        self.bridge.send({"type": "confirm_action", "action_id": aid, "approved": approved})

    def _handle_event(self, ev: dict[str, Any]) -> None:
        if "_hud" in ev:
            self._set_orb_state(str(ev.get("state") or "ready"), str(ev.get("text") or ""))
            return
        etype = ev.get("type")
        data = ev.get("data") or {}
        if etype == "agent_started":
            self._set_orb_state("working", "Planning...")
        elif etype == "computer_plan_ready":
            self._set_orb_state("working", str(data.get("description") or "Working..."))
        elif etype == "confirmation_required":
            self._pending_action_id = data.get("task_id")
            prompt = str(data.get("prompt") or data.get("description") or "Approve action?")
            self._set_orb_state("approval", prompt)
        elif etype == "assistant_message":
            msg = str(data.get("text") or data.get("message") or "")
            if msg and self._orb_state != "approval":
                self.msg_lbl.config(text=msg[:240])
        elif etype == "task_completed":
            verified = data.get("verified")
            self._set_orb_state("verified" if verified is not False else "error")
            if verified is not False:
                self.root.after(2500, lambda: self._reset_ready_if_idle())
        elif etype == "task_failed":
            self._set_orb_state("error", str(data.get("reason") or "Task failed."))
        elif etype == "task_cancelled":
            self._set_orb_state("ready", "Action cancelled.")

    def _reset_ready_if_idle(self) -> None:
        if self._orb_state == "verified":
            self._set_orb_state("ready")

    def _tick(self) -> None:
        while True:
            try:
                ev = self.incoming.get_nowait()
            except queue.Empty:
                break
            self._handle_event(ev)

        # Keep topmost gently + subtle alive pulse
        self._pulse_phase = (self._pulse_phase + 1) % 24
        pad = 2 if self._orb_state in {"working", "approval"} and self._pulse_phase < 12 else 0
        self.canvas.coords(self._ring_id, 3 + pad, 3 + pad, 45 - pad, 45 - pad)
        self.root.after(120, self._tick)

    def close(self) -> None:
        self.bridge.stop()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def launch_floating_orb(*, ws_url: str = DEFAULT_WS_URL, ui_url: str = DEFAULT_UI_URL) -> int:
    """Launch the always-on-top mini orb HUD. Returns 0 cleanly on exit."""
    try:
        hud = FloatingOrbHUD(ws_url=ws_url, ui_url=ui_url)
        hud.run()
        return 0
    except Exception as exc:  # noqa: BLE001
        logger.error("Floating orb HUD failed to start: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(launch_floating_orb())
