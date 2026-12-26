"""System & Clipboard Controller for Windows-first OS settings and telemetry.

Provides typed, safe primitives (zero raw shell):
- System status (CPU, RAM, disk, battery, monitors) via psutil
- Audio volume get/set & mute toggle (pycaw on Windows)
- Dark/light theme get/set (Windows Registry + WM_SETTINGCHANGE)
- Clipboard read/write (pyperclip, with secret redaction notice)
- Screen lock & power actions (gated by ConfirmationInterlock in firewall)
"""

from __future__ import annotations

import ctypes
import logging
import platform
import re
from typing import Any

import psutil

from app.desktop.window_controller import WindowController, default_window_controller

logger = logging.getLogger(__name__)

IS_WINDOWS = platform.system().lower() == "windows"

_SECRET_PATTERN = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9._-]{20,})"
)

_PERSONALIZE_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"


def _looks_like_secret(text: str) -> bool:
    return bool(_SECRET_PATTERN.search(text or ""))


class SystemController:
    """Typed OS settings, telemetry, and clipboard controller."""

    def __init__(self, window_controller: WindowController | None = None) -> None:
        self.window_controller = window_controller or default_window_controller

    def get_system_status(self) -> dict[str, Any]:
        """Return live CPU, RAM, disk, battery, and monitor status."""
        cpu_pct = psutil.cpu_percent(interval=0.1)
        mem = psutil.virtual_memory()
        disk_root = "C:\\" if IS_WINDOWS else "/"
        disk = psutil.disk_usage(disk_root)
        batt = psutil.sensors_battery()
        monitors = [m.to_dict() for m in self.window_controller.get_monitors()]

        battery_info: dict[str, Any] | None = None
        if batt is not None:
            battery_info = {
                "percent": round(batt.percent, 1),
                "plugged_in": bool(batt.power_plugged),
                "secs_left": None if batt.secsleft in (-1, -2) else int(batt.secsleft),
            }

        parts = [
            f"CPU {cpu_pct:.0f}%",
            f"RAM {mem.percent:.0f}% ({mem.used // (1024**3)}/{mem.total // (1024**3)} GB)",
            f"Disk {disk.percent:.0f}% free {disk.free // (1024**3)} GB",
        ]
        if battery_info is not None:
            plug = "charging" if battery_info["plugged_in"] else "on battery"
            parts.append(f"Battery {battery_info['percent']:.0f}% ({plug})")

        return {
            "success": True,
            "action": "get_system_status",
            "platform": platform.platform(),
            "cpu_percent": cpu_pct,
            "memory_percent": mem.percent,
            "memory_used_gb": round(mem.used / (1024**3), 1),
            "memory_total_gb": round(mem.total / (1024**3), 1),
            "disk_percent": disk.percent,
            "disk_free_gb": round(disk.free / (1024**3), 1),
            "battery": battery_info,
            "monitors": monitors,
            "dark_mode": self.get_dark_mode().get("enabled"),
            "message": "System status: " + " · ".join(parts) + ".",
        }

    def _get_audio_endpoint(self) -> Any:
        from comtypes import CLSCTX_ALL  # type: ignore[import-untyped]
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume  # type: ignore[import-untyped]

        devices = AudioUtilities.GetSpeakers()
        if hasattr(devices, "EndpointVolume"):
            return devices.EndpointVolume
        interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        return ctypes.cast(interface, ctypes.POINTER(IAudioEndpointVolume))

    def get_volume(self) -> dict[str, Any]:
        """Read current master speaker volume (0–100) and mute state."""
        if not IS_WINDOWS:
            return {"success": False, "action": "get_volume", "error": "unsupported_platform", "message": "Audio control requires Windows."}
        try:
            endpoint = self._get_audio_endpoint()
            level = round(float(endpoint.GetMasterVolumeLevelScalar()) * 100)
            muted = bool(endpoint.GetMute())
            state_txt = "muted" if muted else f"{level}%"
            return {
                "success": True,
                "action": "get_volume",
                "level": level,
                "muted": muted,
                "message": f"Volume is currently {state_txt}.",
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("get_volume failed: %s", exc)
            return {
                "success": False,
                "action": "get_volume",
                "error": str(exc),
                "message": f"Could not read volume: {exc}",
            }

    def set_volume(self, level: int) -> dict[str, Any]:
        """Set master speaker volume to ``level`` (clamped to 0–100)."""
        if not IS_WINDOWS:
            return {"success": False, "action": "set_volume", "error": "unsupported_platform", "message": "Audio control requires Windows."}
        target = max(0, min(100, int(level)))
        try:
            endpoint = self._get_audio_endpoint()
            endpoint.SetMasterVolumeLevelScalar(target / 100.0, None)
            if target > 0:
                endpoint.SetMute(0, None)
            return {
                "success": True,
                "action": "set_volume",
                "level": target,
                "muted": target == 0,
                "message": f"Set volume to {target}%.",
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("set_volume failed: %s", exc)
            return {
                "success": False,
                "action": "set_volume",
                "error": str(exc),
                "message": f"Could not set volume: {exc}",
            }

    def toggle_mute(self, muted: bool | None = None) -> dict[str, Any]:
        """Mute, unmute, or toggle the master audio output."""
        if not IS_WINDOWS:
            return {"success": False, "action": "toggle_mute", "error": "unsupported_platform", "message": "Audio control requires Windows."}
        try:
            endpoint = self._get_audio_endpoint()
            current = bool(endpoint.GetMute())
            target = (not current) if muted is None else bool(muted)
            endpoint.SetMute(1 if target else 0, None)
            return {
                "success": True,
                "action": "toggle_mute",
                "muted": target,
                "message": "Audio muted." if target else "Audio unmuted.",
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("toggle_mute failed: %s", exc)
            return {
                "success": False,
                "action": "toggle_mute",
                "error": str(exc),
                "message": f"Could not change mute state: {exc}",
            }

    def get_dark_mode(self) -> dict[str, Any]:
        """Read current Windows dark mode state."""
        if not IS_WINDOWS:
            return {"success": False, "action": "get_dark_mode", "enabled": None, "message": "Theme inspection requires Windows."}
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PERSONALIZE_REG_PATH, 0, winreg.KEY_READ) as key:
                apps_light, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            enabled = int(apps_light) == 0
            return {
                "success": True,
                "action": "get_dark_mode",
                "enabled": enabled,
                "message": f"Dark mode is currently {'on' if enabled else 'off'}.",
            }
        except Exception as exc:  # noqa: BLE001
            logger.debug("get_dark_mode failed: %s", exc)
            return {"success": False, "action": "get_dark_mode", "enabled": None, "error": str(exc)}

    def set_dark_mode(self, enabled: bool) -> dict[str, Any]:
        """Switch Windows app and system theme between dark and light mode."""
        if not IS_WINDOWS:
            return {"success": False, "action": "set_dark_mode", "error": "unsupported_platform", "message": "Theme control requires Windows."}
        prev = self.get_dark_mode().get("enabled")
        value = 0 if enabled else 1
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                _PERSONALIZE_REG_PATH,
                0,
                winreg.KEY_SET_VALUE,
            ) as key:
                winreg.SetValueEx(key, "AppsUseLightTheme", 0, winreg.REG_DWORD, value)
                winreg.SetValueEx(key, "SystemUsesLightTheme", 0, winreg.REG_DWORD, value)

            # Notify running apps of the theme change without blocking.
            HWND_BROADCAST = 0xFFFF
            WM_SETTINGCHANGE = 0x001A
            SMTO_ABORTIFHUNG = 0x0002
            result = ctypes.c_size_t(0)
            ctypes.windll.user32.SendMessageTimeoutW(
                HWND_BROADCAST,
                WM_SETTINGCHANGE,
                0,
                "ImmersiveColorSet",
                SMTO_ABORTIFHUNG,
                1000,
                ctypes.byref(result),
            )
            return {
                "success": True,
                "action": "set_dark_mode",
                "enabled": bool(enabled),
                "previous_enabled": prev,
                "undo_hint": {"tool": "set_dark_mode", "arguments": {"enabled": bool(prev)}} if prev is not None else None,
                "message": f"Turned dark mode {'on' if enabled else 'off'}.",
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("set_dark_mode failed: %s", exc)
            return {
                "success": False,
                "action": "set_dark_mode",
                "error": str(exc),
                "message": f"Could not change dark mode: {exc}",
            }

    def clipboard_read(self) -> dict[str, Any]:
        """Read text from the system clipboard (masks likely API secrets)."""
        try:
            import pyperclip  # type: ignore[import-untyped]

            content = str(pyperclip.paste() or "")
            if _looks_like_secret(content):
                return {
                    "success": True,
                    "action": "clipboard_read",
                    "length": len(content),
                    "redacted": True,
                    "text": "[REDACTED — clipboard appears to contain a secret/token]",
                    "message": "Clipboard appears to contain a secret/token, so its value was redacted.",
                }
            preview = content if len(content) <= 200 else content[:200] + "..."
            return {
                "success": True,
                "action": "clipboard_read",
                "length": len(content),
                "redacted": False,
                "text": content,
                "message": f"Clipboard contains: {preview}" if content else "Clipboard is empty.",
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("clipboard_read failed: %s", exc)
            return {
                "success": False,
                "action": "clipboard_read",
                "error": str(exc),
                "message": f"Could not read clipboard: {exc}",
            }

    def clipboard_write(self, text: str) -> dict[str, Any]:
        """Copy text to the system clipboard."""
        payload = str(text or "")
        try:
            import pyperclip  # type: ignore[import-untyped]

            pyperclip.copy(payload)
            return {
                "success": True,
                "action": "clipboard_write",
                "length": len(payload),
                "message": f"Copied {len(payload)} character{'s' if len(payload) != 1 else ''} to clipboard.",
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("clipboard_write failed: %s", exc)
            return {
                "success": False,
                "action": "clipboard_write",
                "error": str(exc),
                "message": f"Could not write to clipboard: {exc}",
            }

    def lock_screen(self) -> dict[str, Any]:
        """Lock the Windows workstation (always confirmation-gated by firewall)."""
        if not IS_WINDOWS:
            return {"success": False, "action": "lock_screen", "error": "unsupported_platform", "message": "Lock screen requires Windows."}
        try:
            ok = bool(ctypes.windll.user32.LockWorkStation())
            return {
                "success": ok,
                "action": "lock_screen",
                "message": "Workstation locked." if ok else "Could not lock workstation.",
            }
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "action": "lock_screen", "error": str(exc), "message": f"Lock failed: {exc}"}

    def power_action(self, action: str) -> dict[str, Any]:
        """Sleep, restart, or shut down the machine (always confirmation-gated)."""
        act = str(action or "").strip().lower()
        if act not in {"sleep", "restart", "shutdown"}:
            return {
                "success": False,
                "action": "power_action",
                "error": "invalid_power_action",
                "message": "Supported power actions are: sleep, restart, shutdown.",
            }
        if not IS_WINDOWS:
            return {"success": False, "action": "power_action", "error": "unsupported_platform", "message": "Power control requires Windows."}
        try:
            if act == "sleep":
                ok = bool(ctypes.windll.powrprof.SetSuspendState(0, 1, 0))
            elif act == "restart":
                import subprocess

                subprocess.Popen(["shutdown", "/r", "/t", "5"])
                ok = True
            else:
                import subprocess

                subprocess.Popen(["shutdown", "/s", "/t", "5"])
                ok = True
            return {
                "success": ok,
                "action": "power_action",
                "power_action": act,
                "message": f"Initiated {act}." if ok else f"Could not initiate {act}.",
            }
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "action": "power_action", "error": str(exc), "message": f"Power action failed: {exc}"}


default_system_controller = SystemController()

__all__ = ["SystemController", "default_system_controller"]
