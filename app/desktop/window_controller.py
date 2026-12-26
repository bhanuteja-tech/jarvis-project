"""Window Controller for inspecting, enumerating, and focusing application windows.

Uses Windows user32 API via ctypes with defensive error handling,
interactive desktop station attachment, and reliable foreground window switching.
"""

from __future__ import annotations

import ctypes
import logging
import platform
import re
import time
from typing import Any

logger = logging.getLogger(__name__)

IS_WINDOWS = platform.system().lower() == "windows"

if IS_WINDOWS:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_int, ctypes.POINTER(ctypes.c_int))
else:
    user32 = None
    kernel32 = None


def attach_to_default_desktop() -> None:
    """Attach the calling thread to the interactive user desktop if running on Windows."""
    if not IS_WINDOWS or user32 is None:
        return
    try:
        # DESKTOP_ALL_ACCESS = 0x01FF
        hdesk = user32.OpenDesktopW("Default", 0, False, 0x01FF)
        if hdesk:
            user32.SetThreadDesktop(hdesk)
    except Exception as exc:  # noqa: BLE001
        logger.debug("attach_to_default_desktop error: %s", exc)


class WindowController:
    """Controls OS windows, retrieves active window, and handles focus."""

    def list_windows(self) -> list[dict[str, Any]]:
        """List all visible top-level windows from the interactive desktop."""
        if not IS_WINDOWS or user32 is None:
            return []

        attach_to_default_desktop()
        windows: list[dict[str, Any]] = []

        def enum_windows_callback(hwnd: int, lparam: Any) -> bool:
            if user32.IsWindowVisible(hwnd):
                length = user32.GetWindowTextLengthW(hwnd)
                if length > 0:
                    buff = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buff, length + 1)
                    title = buff.value.strip()
                    # Filter out empty or common hidden overlay windows
                    if title and title not in {"Program Manager", "Settings"}:
                        pid = ctypes.c_ulong()
                        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                        windows.append(
                            {
                                "window_id": str(hwnd),
                                "hwnd": hwnd,
                                "title": title,
                                "pid": pid.value,
                            }
                        )
            return True

        cb = WNDENUMPROC(enum_windows_callback)
        user32.EnumWindows(cb, 0)
        return windows

    def list_open_windows(self) -> list[dict[str, Any]]:
        """Alias for list_windows to maintain backward compatibility."""
        return self.list_windows()

    def get_active_window(self) -> dict[str, Any] | None:
        """Get information about the currently focused foreground window."""
        if not IS_WINDOWS or user32 is None:
            return None

        attach_to_default_desktop()
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None

        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buff = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buff, length + 1)
            title = buff.value.strip()

        pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

        return {
            "window_id": str(hwnd),
            "hwnd": hwnd,
            "title": title,
            "pid": pid.value,
        }

    def get_window_title(self, hwnd: int) -> str:
        """Get window title by handle."""
        if not IS_WINDOWS or user32 is None or not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        if length > 0:
            buff = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buff, length + 1)
            return buff.value.strip()
        return ""

    def get_process_id(self, hwnd: int) -> int | None:
        """Get process ID for window handle."""
        if not IS_WINDOWS or user32 is None or not hwnd:
            return None
        pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value

    def get_bounds(self, hwnd: int) -> dict[str, int] | None:
        """Get bounding rectangle coordinates (left, top, right, bottom, width, height)."""
        if not IS_WINDOWS or user32 is None or not hwnd:
            return None

        class RECT(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        rect = RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return {
                "left": rect.left,
                "top": rect.top,
                "right": rect.right,
                "bottom": rect.bottom,
                "width": rect.right - rect.left,
                "height": rect.bottom - rect.top,
            }
        return None

    def get_window_bounds(self, hwnd: int) -> dict[str, int] | None:
        """Alias for get_bounds."""
        return self.get_bounds(hwnd)

    def is_window_visible(self, hwnd: int) -> bool:
        """Check if window handle is visible."""
        if not IS_WINDOWS or user32 is None or not hwnd:
            return False
        return bool(user32.IsWindowVisible(hwnd))

    def is_window_active(self, hwnd: int) -> bool:
        """Check if target window is currently the foreground active window."""
        if not IS_WINDOWS or user32 is None or not hwnd:
            return False
        attach_to_default_desktop()
        return int(user32.GetForegroundWindow()) == int(hwnd)

    def find_window(
        self,
        pattern_or_title: str,
        app_canonical: str | None = None,
    ) -> dict[str, Any] | None:
        """Find the first window matching a title substring, regex pattern, or process name."""
        attach_to_default_desktop()
        regex = re.compile(pattern_or_title, re.IGNORECASE)

        # First check windows by title
        open_wins = self.list_windows()
        for win in open_wins:
            if regex.search(win["title"]):
                return win

        # Second check: match by process name if app_canonical given
        if app_canonical:
            import psutil

            canonical_lower = app_canonical.lower().replace(" ", "_")
            search_procs = {canonical_lower, f"{canonical_lower}.exe"}
            if "chrome" in canonical_lower:
                search_procs.update({"chrome.exe", "chrome"})
            elif "edge" in canonical_lower:
                search_procs.update({"msedge.exe", "msedge"})
            elif "code" in canonical_lower:
                search_procs.update({"code.exe", "code"})
            elif "explorer" in canonical_lower:
                search_procs.update({"explorer.exe", "explorer"})
            elif "whatsapp" in canonical_lower:
                search_procs.update({"whatsapp.exe", "whatsapp"})

            for win in open_wins:
                pid = win.get("pid")
                if pid:
                    try:
                        p = psutil.Process(pid)
                        if p.name().lower() in search_procs:
                            return win
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue

        return None

    def find_window_by_title(self, pattern: str) -> dict[str, Any] | None:
        """Find the first window matching a title substring or regex pattern."""
        return self.find_window(pattern)

    def bring_to_front(self, hwnd: int) -> bool:
        """Bring target window to the foreground using Windows thread input attachment."""
        if not IS_WINDOWS or user32 is None or not hwnd:
            return False

        attach_to_default_desktop()

        try:
            fg_hwnd = user32.GetForegroundWindow()
            cur_thread = kernel32.GetCurrentThreadId() if kernel32 else 0
            fg_thread = (
                user32.GetWindowThreadProcessId(fg_hwnd, None) if (user32 and fg_hwnd) else 0
            )

            attached = False
            if fg_thread and cur_thread and fg_thread != cur_thread:
                attached = bool(user32.AttachThreadInput(cur_thread, fg_thread, True))

            # If minimized (iconic), restore it (SW_RESTORE = 9), else show (SW_SHOW = 5)
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)
            else:
                user32.ShowWindow(hwnd, 5)

            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)

            # Fallback bypass: synthesize Alt keypress to release foreground lock
            time.sleep(0.06)
            if user32.GetForegroundWindow() != hwnd:
                user32.keybd_event(0x12, 0, 0, 0)  # VK_MENU down
                user32.SetForegroundWindow(hwnd)
                user32.keybd_event(0x12, 0, 2, 0)  # VK_MENU up

            if attached and fg_thread and cur_thread:
                user32.AttachThreadInput(cur_thread, fg_thread, False)

            time.sleep(0.05)
            is_active = user32.GetForegroundWindow() == hwnd
            logger.info("bring_to_front hwnd=%s active=%s", hwnd, is_active)
            return is_active
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not bring window %s to front: %s", hwnd, exc)
            return False

    def focus_window(self, hwnd_or_title: int | str) -> bool:
        """Bring target window to the foreground."""
        if not IS_WINDOWS or user32 is None:
            return False

        hwnd: int | None = None
        if isinstance(hwnd_or_title, int):
            hwnd = hwnd_or_title
        else:
            win = self.find_window_by_title(str(hwnd_or_title))
            if win:
                hwnd = win["hwnd"]

        if hwnd:
            return self.bring_to_front(hwnd)
        return False

    def get_monitors(self) -> list[Any]:
        """Return display monitors with physical and work-area geometry."""
        from app.desktop.os_backend import MonitorInfo

        if not IS_WINDOWS or user32 is None:
            return [MonitorInfo(0, 0, 0, 1920, 1080, 0, 0, 1920, 1040, True, 1.0)]

        class _RECT(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_ulong),
                ("rcMonitor", _RECT),
                ("rcWork", _RECT),
                ("dwFlags", ctypes.c_ulong),
            ]

        monitors: list[MonitorInfo] = []
        MONITORENUMPROC = ctypes.WINFUNCTYPE(
            ctypes.c_int, ctypes.c_size_t, ctypes.c_size_t, ctypes.POINTER(_RECT), ctypes.c_size_t
        )

        def _cb(hmon: int, hdc: int, lprect: Any, lparam: int) -> int:
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                rm = info.rcMonitor
                rw = info.rcWork
                dpi_scale = 1.0
                try:
                    dpi = user32.GetDpiForSystem()
                    if dpi:
                        dpi_scale = round(float(dpi) / 96.0, 2)
                except Exception:  # noqa: BLE001
                    dpi_scale = 1.0
                monitors.append(
                    MonitorInfo(
                        index=len(monitors),
                        left=int(rm.left),
                        top=int(rm.top),
                        width=int(rm.right - rm.left),
                        height=int(rm.bottom - rm.top),
                        work_left=int(rw.left),
                        work_top=int(rw.top),
                        work_width=int(rw.right - rw.left),
                        work_height=int(rw.bottom - rw.top),
                        is_primary=bool(info.dwFlags & 1),
                        dpi_scale=dpi_scale,
                    )
                )
            return 1

        try:
            user32.EnumDisplayMonitors(0, 0, MONITORENUMPROC(_cb), 0)
        except Exception as exc:  # noqa: BLE001
            logger.debug("EnumDisplayMonitors failed: %s", exc)

        if not monitors:
            w = int(user32.GetSystemMetrics(0)) or 1920
            h = int(user32.GetSystemMetrics(1)) or 1080
            monitors.append(MonitorInfo(0, 0, 0, w, h, 0, 0, w, max(1, h - 40), True, 1.0))
        return monitors

    def _resolve_hwnd(self, hwnd_or_title: int | str | None) -> tuple[int | None, str]:
        if hwnd_or_title is None or str(hwnd_or_title).strip().lower() in {"", "active", "current"}:
            active = self.get_active_window()
            if active:
                return int(active["hwnd"]), str(active.get("title") or "")
            return None, ""
        if isinstance(hwnd_or_title, int):
            return hwnd_or_title, self.get_window_title(hwnd_or_title)
        win = self.find_window_by_title(str(hwnd_or_title))
        if win:
            return int(win["hwnd"]), str(win.get("title") or "")
        return None, ""

    def move_resize_window(
        self,
        hwnd_or_title: int | str | None,
        x: int,
        y: int,
        width: int,
        height: int,
    ) -> dict[str, Any]:
        """Move and resize a window to explicit pixel bounds."""
        if not IS_WINDOWS or user32 is None:
            return {"success": False, "action": "move_resize_window", "error": "unsupported_platform", "message": "Window positioning requires Windows."}
        hwnd, title = self._resolve_hwnd(hwnd_or_title)
        if not hwnd:
            return {"success": False, "action": "move_resize_window", "error": "window_not_found", "message": f"Could not find window '{hwnd_or_title}'."}
        attach_to_default_desktop()
        w = max(120, int(width))
        h = max(80, int(height))
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        ok = bool(user32.MoveWindow(hwnd, int(x), int(y), w, h, True))
        return {
            "success": ok,
            "action": "move_resize_window",
            "title": title,
            "bounds": {"x": int(x), "y": int(y), "width": w, "height": h},
            "message": f"Moved '{title}' to ({x}, {y}) at {w}×{h}." if ok else f"Could not move '{title}'.",
        }

    def snap_window(
        self,
        hwnd_or_title: int | str | None,
        position: str,
        *,
        monitor_index: int = 0,
    ) -> dict[str, Any]:
        """Snap a window to left/right/top/bottom half, maximize, minimize, or restore."""
        if not IS_WINDOWS or user32 is None:
            return {"success": False, "action": "snap_window", "error": "unsupported_platform", "message": "Window snapping requires Windows."}
        hwnd, title = self._resolve_hwnd(hwnd_or_title)
        if not hwnd:
            return {"success": False, "action": "snap_window", "error": "window_not_found", "message": f"Could not find window '{hwnd_or_title}'."}

        pos = str(position or "").strip().lower()
        attach_to_default_desktop()

        if pos == "maximize":
            user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
            return {"success": True, "action": "snap_window", "title": title, "position": pos, "message": f"Maximized '{title}'."}
        if pos == "minimize":
            user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
            return {"success": True, "action": "snap_window", "title": title, "position": pos, "message": f"Minimized '{title}'."}
        if pos == "restore":
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            return {"success": True, "action": "snap_window", "title": title, "position": pos, "message": f"Restored '{title}'."}

        monitors = self.get_monitors()
        mon = monitors[monitor_index] if 0 <= monitor_index < len(monitors) else monitors[0]
        wl, wt, ww, wh = mon.work_left, mon.work_top, mon.work_width, mon.work_height
        half_w = ww // 2
        half_h = wh // 2

        targets = {
            "left": (wl, wt, half_w, wh),
            "right": (wl + half_w, wt, ww - half_w, wh),
            "top": (wl, wt, ww, half_h),
            "bottom": (wl, wt + half_h, ww, wh - half_h),
            "center": (wl + ww // 8, wt + wh // 8, (ww * 3) // 4, (wh * 3) // 4),
        }
        if pos not in targets:
            return {
                "success": False,
                "action": "snap_window",
                "error": "invalid_position",
                "message": "Supported positions: left, right, top, bottom, center, maximize, minimize, restore.",
            }

        x, y, w, h = targets[pos]
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        ok = bool(user32.MoveWindow(hwnd, x, y, w, h, True))
        self.bring_to_front(hwnd)
        return {
            "success": ok,
            "action": "snap_window",
            "title": title,
            "position": pos,
            "bounds": {"x": x, "y": y, "width": w, "height": h},
            "message": f"Snapped '{title}' to {pos}." if ok else f"Could not snap '{title}' to {pos}.",
        }


default_window_controller = WindowController()

__all__ = ["WindowController", "attach_to_default_desktop", "default_window_controller"]
