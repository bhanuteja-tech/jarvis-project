"""Skydive-style transparent always-on-top Floating Orb HUD for JARVIS.

Design inspired by open-source desktop AI orbs (`amunozdev/voiceorbs`,
`Jazzik/AIOrb`, `open-skydive`, `dheerajbatra/Orb`):

- **True transparent floating glass orb** on Windows (`-transparentcolor` +
  `overrideredirect` + `-topmost`) — ZERO rectangular box behind the orb!
- **2× supersampled Pillow rendering** (fluid breathing aurora membranes,
  luminous inner caustic glow, glossy glass specular highlight, rotating 3D
  orbital particle shell, expanding pulse ring during Working / Approval).
- **Dynamic Island–style expandable pill**: click the orb (or press global
  hotkey **`Alt+Space`** from ANY app!) to reveal a sleek rounded command bar
  connected live to `ws://127.0.0.1:8000/ws/computer`.
- **Inline human-in-the-loop approvals**: auto-expands with **Authorize /
  Decline** buttons right under the orb whenever Jarvis asks permission.
- **Draggable** anywhere on screen; stays pinned on top until you click **Exit**
  or type `exit`.

Run standalone:
    python -m app.desktop.floating_orb
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import queue
import sys
import threading
import time
import webbrowser
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_WS_URL = "ws://127.0.0.1:8000/ws/computer"
DEFAULT_UI_URL = "http://127.0.0.1:8000/app/computer"
DEFAULT_ACTIVITY_URL = "http://127.0.0.1:8000/api/voice/activity"
_SINGLE_INSTANCE_PORT = 47621

# Sentinel chroma-key color made 100% transparent on Windows (never used in UI).
_CHROMA_KEY = "#010203"

# state -> (c1_rgb, c2_rgb, c3_rgb, hex_accent, label, speed, amp)
_STATE_STYLES: dict[
    str,
    tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], str, str, float, float],
] = {
    "connecting": ((71, 85, 105), (51, 65, 85), (100, 116, 139), "#94a3b8", "Connecting...", 1.1, 0.04),
    "ready": ((56, 189, 248), (37, 99, 235), (79, 70, 229), "#38bdf8", "Ready", 1.25, 0.055),
    "listening": ((34, 211, 238), (6, 182, 212), (59, 130, 246), "#22d3ee", "Listening", 2.4, 0.12),
    "working": ((167, 139, 250), (99, 102, 241), (56, 189, 248), "#a78bfa", "Working...", 2.8, 0.10),
    "approval": ((251, 191, 36), (245, 158, 11), (217, 119, 6), "#fbbf24", "Approval needed", 2.3, 0.09),
    "verified": ((52, 211, 153), (16, 185, 129), (34, 211, 238), "#34d399", "Done", 1.6, 0.08),
    "error": ((251, 113, 133), (239, 68, 68), (185, 28, 28), "#fb7185", "Stopped", 1.5, 0.07),
}

# Backwards-compatible alias map for tests
_STATE_COLORS: dict[str, tuple[str, str, str]] = {
    k: (v[3], v[3], v[4]) for k, v in _STATE_STYLES.items()
}


def _render_orb_frame(
    *,
    size: int,
    state: str,
    phase: float,
    hovered: bool = False,
) -> Any:
    """Render one crisp 2× supersampled luminous glass orb image via Pillow."""
    from PIL import Image, ImageDraw

    c1, c2, c3, _hex, _lbl, _spd, amp = _STATE_STYLES.get(state, _STATE_STYLES["ready"])
    scale = 2
    s = size * scale
    cx = s / 2.0
    cy = s / 2.0
    base_r = s * (0.315 if hovered else 0.295) * (1.0 + 0.045 * math.sin(phase * 1.4))

    # Composite onto dark chroma key background so transparent edges stay clean.
    bg = Image.new("RGBA", (s, s), (1, 2, 3, 255))
    overlay = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # 1. Soft stepped halo glow (fast, crisp, no hard cutoff ring)
    for i in range(6, 0, -1):
        frac = i / 6.0
        rr = base_r * (1.08 + frac * 0.44)
        alpha = int((1.0 - frac * 0.82) * (62 if hovered else 46))
        draw.ellipse(
            [cx - rr, cy - rr, cx + rr, cy + rr],
            fill=(c1[0], c1[1], c1[2], alpha),
        )

    # 2. Acoustic pulse ripple for active states
    if state in ("listening", "working", "approval"):
        prog = (phase * 0.35) % 1.0
        rr = base_r * (1.05 + prog * 0.56)
        alpha = int((1.0 - prog) * 165)
        draw.ellipse(
            [cx - rr, cy - rr, cx + rr, cy + rr],
            outline=(c1[0], c1[1], c1[2], alpha),
            width=max(2, scale),
        )

    # 3. Harmonic organic membrane polygons (back + front layers)
    def _blob_points(radius: float, ph: float, local_amp: float, n: int = 56) -> list[tuple[float, float]]:
        pts: list[tuple[float, float]] = []
        for idx in range(n):
            ang = (idx / n) * math.tau
            wave = (
                math.sin(ang * 3.0 + ph) * 0.55
                + math.cos(ang * 5.0 - ph * 1.35) * 0.3
                + math.sin(ang * 2.0 + ph * 0.7) * 0.15
            )
            r = radius * (1.0 + wave * local_amp)
            pts.append((cx + math.cos(ang) * r, cy + math.sin(ang) * r))
        return pts

    draw.polygon(_blob_points(base_r * 1.08, -phase * 1.05 + 1.1, amp * 1.1), fill=(*c3, 125))
    draw.polygon(_blob_points(base_r * 1.00, phase * 1.25, amp * 0.92), fill=(*c2, 235))

    # 4. Swirling internal aurora caustic lobe
    lx = cx + math.cos(phase * 0.9) * base_r * 0.24
    ly = cy + math.sin(phase * 1.1) * base_r * 0.20
    lr = base_r * 0.62
    draw.ellipse([lx - lr, ly - lr, lx + lr, ly + lr], fill=(*c1, 165))

    # 5. Glossy specular glass core highlight (Apple Intelligence / voiceorbs feel)
    for k in range(3):
        frac = (3 - k) / 3.0
        hr = base_r * (0.28 + frac * 0.26)
        hx = cx - base_r * 0.26
        hy = cy - base_r * 0.26
        draw.ellipse(
            [hx - hr, hy - hr, hx + hr, hy + hr],
            fill=(240, 249, 255, int((1.0 - frac * 0.55) * 120)),
        )

    # 6. Delicate orbiting 3D particle nodes (back -> front depth sizing)
    node_count = 7 if state in ("working", "approval") else 4
    tilt = 0.36
    rot = phase * (0.42 if state in ("working", "approval") else 0.18)
    for i in range(node_count):
        theta = phase * (0.9 + (i % 3) * 0.16) + (i * math.tau) / node_count
        rx = base_r * 1.38
        ry = rx * tilt
        px0 = math.cos(theta) * rx
        py0 = math.sin(theta) * ry
        px = cx + px0 * math.cos(rot) - py0 * math.sin(rot)
        py = cy + px0 * math.sin(rot) + py0 * math.cos(rot)
        depth = (math.sin(theta) + 1.0) / 2.0
        pr = (2.1 + depth * 2.1) * scale
        draw.ellipse(
            [px - pr, py - pr, px + pr, py + pr],
            fill=(224, 242, 254, int(110 + depth * 145)),
        )

    comp = Image.alpha_composite(bg, overlay).resize((size, size), Image.Resampling.LANCZOS)
    return comp


class _WsBridge:
    """Background thread owning the async WebSocket loop to the Jarvis server."""

    def __init__(self, ws_url: str, incoming: queue.Queue[dict[str, Any]]) -> None:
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
                    self.incoming.put({"_hud": "state", "state": "ready", "text": "Ready · Alt+Space"})

                    async def _sender() -> None:
                        while not self._stop.is_set():
                            try:
                                msg = self.outgoing.get_nowait()
                            except queue.Empty:
                                await asyncio.sleep(0.04)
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
    """Transparent always-on-top luminous glass orb + Dynamic Island command pill."""

    def __init__(
        self,
        *,
        ws_url: str = DEFAULT_WS_URL,
        ui_url: str = DEFAULT_UI_URL,
        enable_hotkey: bool = True,
    ) -> None:
        import tkinter as tk

        from PIL import ImageTk

        self.tk = tk
        self._ImageTk = ImageTk
        self.ws_url = ws_url
        self.ui_url = ui_url
        self.incoming: queue.Queue[dict[str, Any]] = queue.Queue()
        self.bridge = _WsBridge(ws_url, self.incoming)

        self.root = tk.Tk()
        self.root.title("JARVIS Floating Orb")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=_CHROMA_KEY)
        if sys.platform == "win32":
            try:
                self.root.wm_attributes("-transparentcolor", _CHROMA_KEY)
            except Exception:  # noqa: BLE001
                self.root.attributes("-alpha", 0.94)

        self._orb_size = 76
        self._mini_size = 24
        self._parked = False
        self._last_activity_seq = -1
        self._orb_state = "connecting"
        self._phase = 0.0
        self._last_frame_t = time.monotonic()
        self._hovered = False
        self._expanded = False
        self._pending_action_id: str | None = None
        self._drag_origin: tuple[int, int] | None = None
        self._drag_moved = False
        self._photo_ref: Any = None
        self._hotkey_listener: Any = None

        # Anchor cleanly at top-center of primary display
        sw = self.root.winfo_screenwidth()
        self._x = max(16, (sw - self._orb_size) // 2)
        self._y = 10
        self.root.geometry(f"+{self._x}+{self._y}")

        # Transparent wrapper holding ONLY the circular orb + optional pill below it
        self.shell = tk.Frame(self.root, bg=_CHROMA_KEY)
        self.shell.pack()

        self.orb_label = tk.Label(
            self.shell,
            bg=_CHROMA_KEY,
            borderwidth=0,
            highlightthickness=0,
            cursor="hand2",
        )
        self.orb_label.pack(side="top")
        self.orb_label.bind("<ButtonPress-1>", self._on_drag_start)
        self.orb_label.bind("<B1-Motion>", self._on_drag_move)
        self.orb_label.bind("<ButtonRelease-1>", self._on_orb_release)
        self.orb_label.bind("<Enter>", lambda _e: setattr(self, "_hovered", True))
        self.orb_label.bind("<Leave>", lambda _e: setattr(self, "_hovered", False))
        # Right-click menu fallback (Park keeps listening; Quit closes fully)
        self.menu = tk.Menu(self.root, tearoff=0, bg="#0f172a", fg="#e2e8f0")
        self.menu.add_command(
            label="Toggle command bar (Alt+Space)",
            command=lambda: self._wake_and_expand(),
        )
        self.menu.add_command(
            label="Open Jarvis UI (Voice + Full View)",
            command=lambda: webbrowser.open(self.ui_url),
        )
        self.menu.add_separator()
        self.menu.add_command(
            label="Minimize to Corner Dot (Auto-wakes on voice)",
            command=self._park_to_dot,
        )
        self.menu.add_command(label="Quit Orb Completely", command=self.close)
        self.orb_label.bind("<Button-3>", self._show_context_menu)

        # Sleek Dynamic Island–style pill (hidden while collapsed!)
        self.panel = tk.Frame(
            self.shell,
            bg="#0b1120",
            highlightthickness=1,
            highlightbackground="#1e3a5f",
            padx=12,
            pady=9,
        )

        self.header_row = tk.Frame(self.panel, bg="#0b1120")
        self.header_row.pack(fill="x")

        self.status_lbl = tk.Label(
            self.header_row,
            text="JARVIS · Ready",
            fg="#38bdf8",
            bg="#0b1120",
            font=("Segoe UI", 9, "bold"),
        )
        self.status_lbl.pack(side="left")

        btn_exit = tk.Button(
            self.header_row,
            text="Hide",
            command=self._park_to_dot,
            bg="#1e293b",
            fg="#fbbf24",
            activebackground="#334155",
            activeforeground="#fde68a",
            relief="flat",
            font=("Segoe UI", 8),
            padx=7,
            pady=1,
            cursor="hand2",
        )
        btn_exit.pack(side="right", padx=(4, 0))

        btn_ui = tk.Button(
            self.header_row,
            text="Full UI",
            command=lambda: webbrowser.open(self.ui_url),
            bg="#1e293b",
            fg="#cbd5e1",
            activebackground="#334155",
            activeforeground="#f8fafc",
            relief="flat",
            font=("Segoe UI", 8),
            padx=7,
            pady=1,
            cursor="hand2",
        )
        btn_ui.pack(side="right")

        self.msg_lbl = tk.Label(
            self.panel,
            text="Press Alt+Space anytime from any app. Type a task & hit Enter.",
            fg="#e2e8f0",
            bg="#0b1120",
            font=("Segoe UI", 9),
            wraplength=330,
            justify="left",
            anchor="w",
        )
        self.msg_lbl.pack(fill="x", pady=(6, 6))

        # Inline approval buttons (shown ONLY when confirmation is needed)
        self.confirm_row = tk.Frame(self.panel, bg="#0b1120")
        self.btn_approve = tk.Button(
            self.confirm_row,
            text="Authorize",
            command=lambda: self._send_confirmation(True),
            bg="#d97706",
            fg="#ffffff",
            activebackground="#f59e0b",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=14,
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
            padx=14,
            pady=3,
            cursor="hand2",
        )
        self.btn_decline.pack(side="left")

        # Input row
        self.input_row = tk.Frame(self.panel, bg="#0b1120")
        self.input_row.pack(fill="x", pady=(3, 0))
        self.entry = tk.Entry(
            self.input_row,
            bg="#172033",
            fg="#f8fafc",
            insertbackground="#38bdf8",
            relief="flat",
            font=("Segoe UI", 9),
            width=36,
        )
        self.entry.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 6))
        self.entry.bind("<Return>", self._on_submit)
        self.entry.bind("<Escape>", lambda _e: self._set_expanded(False))

        btn_send = tk.Button(
            self.input_row,
            text="Run",
            command=self._on_submit,
            bg="#0284c7",
            fg="#ffffff",
            activebackground="#0ea5e9",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=12,
            pady=3,
            cursor="hand2",
        )
        btn_send.pack(side="right")

        self._set_orb_state("connecting", "Connecting to Jarvis...")
        self.bridge.start()
        self._start_activity_watcher()
        if enable_hotkey:
            self._start_global_hotkey()
        self._tick()

    def _start_activity_watcher(self) -> None:
        """Poll zero-PII /api/voice/activity so the orb wakes back up when you speak."""
        import urllib.request

        def _poll() -> None:
            while not self.bridge._stop.is_set():
                try:
                    with urllib.request.urlopen(DEFAULT_ACTIVITY_URL, timeout=1.5) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    seq = int(data.get("seq", 0) or 0)
                    state = str(data.get("state") or "listening")
                    if self._last_activity_seq < 0:
                        self._last_activity_seq = seq
                    elif seq > self._last_activity_seq:
                        self._last_activity_seq = seq
                        self.incoming.put({"_hud": "wake", "state": state})
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(1.0 if self._parked else 2.5)

        t = threading.Thread(target=_poll, name="jarvis-orb-activity", daemon=True)
        t.start()

    def _park_to_dot(self) -> None:
        """Shrink to a tiny subtle always-on-top dot; wakes automatically on voice or Alt+Space."""
        self._set_expanded(False)
        self._parked = True
        self.root.attributes("-topmost", True)

    def _wake_from_dot(self, state: str | None = None) -> None:
        self._parked = False
        self.root.deiconify()
        self.root.attributes("-topmost", True)
        if state:
            self._set_orb_state(state)

    def _wake_and_expand(self) -> None:
        if self._parked:
            self._wake_from_dot("ready")
            self._set_expanded(True)
        else:
            self._set_expanded(not self._expanded)

    def _start_global_hotkey(self) -> None:
        """Bind Alt+Space globally so the orb pops open from ANY app."""
        try:
            from pynput import keyboard

            def _toggle() -> None:
                self.incoming.put({"_hud": "toggle_expand"})

            self._hotkey_listener = keyboard.GlobalHotKeys({"<alt>+<space>": _toggle})
            self._hotkey_listener.daemon = True
            self._hotkey_listener.start()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Global hotkey unavailable: %s", exc)

    def _show_context_menu(self, event: Any) -> None:
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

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
            self._wake_and_expand()
        self._drag_origin = None

    def _set_expanded(self, expanded: bool) -> None:
        if self._expanded == expanded:
            if expanded:
                self.entry.focus_force()
            return
        self._expanded = expanded
        cx = self.root.winfo_x() + self.root.winfo_width() // 2
        y = self.root.winfo_y()
        if expanded:
            self.panel.pack(side="top", pady=(2, 0))
            self.root.update_idletasks()
            new_w = self.root.winfo_reqwidth()
            sw = self.root.winfo_screenwidth()
            nx = max(8, min(sw - new_w - 8, cx - new_w // 2))
            self.root.geometry(f"+{nx}+{y}")
            self.root.after(40, lambda: self.entry.focus_force())
        else:
            self.panel.pack_forget()
            self.root.update_idletasks()
            nx = max(8, cx - self._orb_size // 2)
            self.root.geometry(f"+{nx}+{y}")

    def _set_orb_state(self, state: str, text: str | None = None) -> None:
        self._orb_state = state if state in _STATE_STYLES else "ready"
        style = _STATE_STYLES[self._orb_state]
        accent = style[3]
        label = style[4]
        self.status_lbl.config(text=f"JARVIS · {label}", fg=accent)
        self.panel.config(highlightbackground=accent if state == "approval" else "#1e3a5f")
        if text is not None:
            self.msg_lbl.config(text=text[:240])
        if self._orb_state == "approval":
            self.confirm_row.pack(fill="x", pady=(0, 6), before=self.input_row)
            self._set_expanded(True)
        else:
            self.confirm_row.pack_forget()

    def _on_submit(self, _event: Any = None) -> None:
        text = self.entry.get().strip()
        if not text:
            return
        if text.lower() in {"exit", "quit", "exit jarvis", "close orb"}:
            self.entry.delete(0, "end")
            self._park_to_dot()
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
            kind = ev.get("_hud")
            if kind == "toggle_expand":
                self._wake_and_expand()
            elif kind == "wake":
                if self._parked:
                    self._wake_from_dot(str(ev.get("state") or "listening"))
                else:
                    self._set_orb_state(str(ev.get("state") or "listening"))
            else:
                self._set_orb_state(str(ev.get("state") or "ready"), str(ev.get("text") or ""))
            return
        etype = ev.get("type")
        data = ev.get("data") or {}
        if etype in ("agent_started", "confirmation_required") and self._parked:
            self._wake_from_dot("working" if etype == "agent_started" else "approval")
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
                self.root.after(2800, self._reset_ready_if_idle)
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

        now = time.monotonic()
        dt = min(0.08, now - self._last_frame_t)
        self._last_frame_t = now
        speed = _STATE_STYLES[self._orb_state][5]
        self._phase += dt * speed

        render_size = self._mini_size if self._parked else self._orb_size
        frame = _render_orb_frame(
            size=render_size,
            state=self._orb_state,
            phase=self._phase,
            hovered=self._hovered,
        )
        self._photo_ref = self._ImageTk.PhotoImage(frame)
        self.orb_label.configure(image=self._photo_ref)
        self.root.after(70 if self._parked else 36, self._tick)  # low CPU when parked!

    def close(self) -> None:
        self.bridge.stop()
        if self._hotkey_listener is not None:
            try:
                self._hotkey_listener.stop()
            except Exception:  # noqa: BLE001
                pass
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def launch_floating_orb(*, ws_url: str = DEFAULT_WS_URL, ui_url: str = DEFAULT_UI_URL) -> int:
    """Launch the transparent always-on-top orb HUD (single-instance). Returns 0 cleanly."""
    import socket

    lock_sock: socket.socket | None = None
    try:
        lock_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        lock_sock.bind(("127.0.0.1", _SINGLE_INSTANCE_PORT))
        lock_sock.listen(1)
    except OSError:
        logger.info("Floating orb HUD already running (port %d busy).", _SINGLE_INSTANCE_PORT)
        if lock_sock is not None:
            lock_sock.close()
        return 0

    try:
        hud = FloatingOrbHUD(ws_url=ws_url, ui_url=ui_url)
        hud.run()
        return 0
    except Exception as exc:  # noqa: BLE001
        logger.error("Floating orb HUD failed to start: %s", exc)
        return 1
    finally:
        try:
            lock_sock.close()
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(launch_floating_orb())
