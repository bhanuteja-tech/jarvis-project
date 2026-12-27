"""Shared OS Action Backend protocol, DPI coordinate normalization, and path guards.

Provides the single typed contract shared by local Windows execution and remote
paired ``jarvis_agent`` execution across Phases A–D of the Skydive-grade plan.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

# Tag written to Win32 INPUT.dwExtraInfo for every Jarvis-synthesized mouse/key
# event so Phase D's physical override listener ignores agent-generated input
# and pauses instantaneously only on genuine human movement or keystrokes.
JARVIS_EVENT_MAGIC: int = 0x4A415256  # ASCII "JARV"

# Protected OS roots & sensitive file/directory names (fail-closed).
_PROTECTED_WINDOWS_ROOTS = (
    "c:\\windows",
    "c:\\program files",
    "c:\\program files (x86)",
    "c:\\programdata",
    "c:\\system volume information",
    "c:\\$recycle.bin",
)
_PROTECTED_POSIX_ROOTS = (
    "/bin",
    "/sbin",
    "/usr",
    "/etc",
    "/System",
    "/Library",
    "/var/root",
    "/proc",
    "/sys",
    "/dev",
)
_SENSITIVE_NAMES = {
    ".ssh",
    ".gnupg",
    ".aws",
    ".azure",
    ".kube",
    ".env",
    "id_rsa",
    "id_ed25519",
    "authorized_keys",
    "known_hosts",
    "credentials",
    "credentials.json",
    "ntuser.dat",
    "sam",
    "security",
}


@dataclass(frozen=True)
class MonitorInfo:
    """Geometry for a single physical/virtual display monitor."""

    index: int
    left: int
    top: int
    width: int
    height: int
    work_left: int
    work_top: int
    work_width: int
    work_height: int
    is_primary: bool = False
    dpi_scale: float = 1.0

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    @property
    def work_right(self) -> int:
        return self.work_left + self.work_width

    @property
    def work_bottom(self) -> int:
        return self.work_top + self.work_height

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "left": self.left,
            "top": self.top,
            "width": self.width,
            "height": self.height,
            "work_left": self.work_left,
            "work_top": self.work_top,
            "work_width": self.work_width,
            "work_height": self.work_height,
            "is_primary": self.is_primary,
            "dpi_scale": self.dpi_scale,
        }


def normalize_to_pixels(
    x: float,
    y: float,
    monitor: MonitorInfo,
    *,
    scale_max: float = 1000.0,
) -> tuple[int, int]:
    """Convert normalized ``[0..scale_max]`` coordinates to physical monitor pixels.

    Handles multi-monitor setups with negative origins (e.g., monitor placed to
    the left of or above the primary display).
    """
    clamped_x = max(0.0, min(scale_max, float(x)))
    clamped_y = max(0.0, min(scale_max, float(y)))
    max_w = max(0, monitor.width - 1)
    max_h = max(0, monitor.height - 1)
    px = monitor.left + round((clamped_x / scale_max) * max_w)
    py = monitor.top + round((clamped_y / scale_max) * max_h)
    return px, py


def pixels_to_normalized(
    px: int,
    py: int,
    monitor: MonitorInfo,
    *,
    scale_max: float = 1000.0,
) -> tuple[int, int]:
    """Convert physical monitor pixels back to normalized ``[0..scale_max]`` coords."""
    max_w = max(1, monitor.width - 1)
    max_h = max(1, monitor.height - 1)
    nx = round(((px - monitor.left) / max_w) * scale_max)
    ny = round(((py - monitor.top) / max_h) * scale_max)
    return max(0, min(int(scale_max), nx)), max(0, min(int(scale_max), ny))


def pixels_to_absolute_sendinput(
    px: int,
    py: int,
    virtual_left: int,
    virtual_top: int,
    virtual_width: int,
    virtual_height: int,
) -> tuple[int, int]:
    """Map physical virtual-desktop pixel coordinates to Win32 ``[0..65535]`` range."""
    vw = max(1, virtual_width - 1)
    vh = max(1, virtual_height - 1)
    ax = round(((px - virtual_left) * 65535) / vw)
    ay = round(((py - virtual_top) * 65535) / vh)
    return max(0, min(65535, ax)), max(0, min(65535, ay))


def is_protected_path(path: str | Path) -> tuple[bool, str | None]:
    """Return ``(True, reason)`` if ``path`` touches a protected OS or secret path."""
    raw = str(path or "").strip()
    if not raw:
        return True, "Path is empty."
    if ".." in raw.replace("\\", "/").split("/"):
        return True, "Path traversal ('..') is not allowed."

    # Check Windows roots against normalized raw string first so Linux servers
    # validating paths for paired Windows agents still fail closed.
    raw_win_lower = raw.replace("/", "\\").lower()
    for win_root in _PROTECTED_WINDOWS_ROOTS:
        if raw_win_lower == win_root or raw_win_lower.startswith(win_root + "\\"):
            return True, f"Protected system path blocked: {raw}"

    raw_parts_lower = {p.lower() for p in raw.replace("\\", "/").split("/") if p}
    raw_hit = raw_parts_lower.intersection(_SENSITIVE_NAMES)
    if raw_hit:
        name = sorted(raw_hit)[0]
        return True, f"Sensitive file or directory blocked: '{name}'."

    try:
        resolved = Path(raw).expanduser().resolve()
    except (OSError, ValueError) as exc:
        return True, f"Invalid path: {exc}"

    resolved_str = str(resolved)
    resolved_lower = resolved_str.lower()

    for win_root in _PROTECTED_WINDOWS_ROOTS:
        if resolved_lower == win_root or resolved_lower.startswith(win_root + "\\"):
            return True, f"Protected system path blocked: {resolved_str}"

    for posix_root in _PROTECTED_POSIX_ROOTS:
        if resolved_str == posix_root or resolved_str.startswith(posix_root + "/"):
            return True, f"Protected system path blocked: {resolved_str}"

    parts_lower = {p.lower() for p in resolved.parts}
    hit = parts_lower.intersection(_SENSITIVE_NAMES)
    if hit:
        name = sorted(hit)[0]
        return True, f"Sensitive file or directory blocked: '{name}'."

    if resolved.name.lower().startswith(".env."):
        return True, f"Sensitive environment file blocked: '{resolved.name}'."

    return False, None


@runtime_checkable
class OsActionBackend(Protocol):
    """Typed OS control backend implemented locally or over ``jarvis_agent`` WS."""

    def get_monitors(self) -> list[MonitorInfo]:
        ...

    def execute_action(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        ...


__all__ = [
    "JARVIS_EVENT_MAGIC",
    "MonitorInfo",
    "OsActionBackend",
    "is_protected_path",
    "normalize_to_pixels",
    "pixels_to_absolute_sendinput",
    "pixels_to_normalized",
]
