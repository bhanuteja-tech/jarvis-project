"""Desktop Controller for opening File Explorer to Desktop, Downloads, and custom directories.

Maintains authoritative directory context in ComputerState so follow-up commands
(such as 'what files are available?' or 'open my resume') inspect the exact active directory.
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from app.desktop.state import ComputerState, default_computer_state
from app.desktop.window_controller import WindowController, default_window_controller

logger = logging.getLogger(__name__)


def get_actual_desktop_path() -> Path:
    """Detect actual user Desktop path, respecting OneDrive sync if active."""
    onedrive_desktop = Path.home() / "OneDrive" / "Desktop"
    if onedrive_desktop.is_dir():
        return onedrive_desktop
    std_desktop = Path.home() / "Desktop"
    if std_desktop.is_dir():
        return std_desktop
    return Path.home()


def _find_child_dir_case_insensitive(base: Path, name: str) -> Path | None:
    """Safely find an immediate child directory matching ``name`` case-insensitively."""
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        return None
    if not base.is_dir():
        return None
    base_resolved = base.resolve()
    for candidate_name in (name, name.capitalize(), name.title(), name.lower()):
        cand = base / candidate_name
        if cand.is_dir():
            resolved = cand.resolve()
            if resolved.parent == base_resolved:
                return resolved
    target_low = name.lower()
    try:
        for entry in base.iterdir():
            if entry.is_dir() and entry.name.lower() == target_low:
                resolved = entry.resolve()
                if resolved.parent == base_resolved:
                    return resolved
    except (PermissionError, OSError):
        return None
    return None


def resolve_folder_path(target: str, parent: str | None = None) -> Path | None:
    """Resolve human folder name (e.g. 'downloads', 'documents', 'desktop', 'music') to a Path.

    Rejects path traversal sequences (``..``) in relative names and preserves
    explicit ``parent`` constraints rather than falling back to unrelated dirs.
    """
    import re

    raw_target = (target or "").strip()
    if not raw_target:
        return None

    cleaned = raw_target.lower()
    cleaned = re.sub(r"\b(?:folder|directory)\b", "", cleaned).strip()
    if not cleaned:
        return None

    home = Path.home()
    desktop_path = get_actual_desktop_path()

    # Reject explicit traversal segments on relative/named targets.
    if ".." in re.split(r"[/\\]", cleaned):
        return None

    # Explicit parent constraint (e.g., target="Music", parent="Desktop").
    if parent:
        parent_clean = re.sub(r"\b(?:folder|directory)\b", "", parent.strip().lower()).strip()
        if ".." in re.split(r"[/\\]", parent_clean):
            return None
        if parent_clean in {"desktop", "the desktop", "my desktop"}:
            return _find_child_dir_case_insensitive(desktop_path, cleaned)
        parent_dir = resolve_folder_path(parent_clean)
        if not parent_dir:
            return None
        return _find_child_dir_case_insensitive(parent_dir, cleaned)

    # Relative "parent/child" syntax (e.g., "desktop/music").
    if "/" in cleaned or "\\" in cleaned:
        parts = [p.strip() for p in re.split(r"[/\\]", cleaned) if p.strip()]
        if len(parts) == 2 and parts[0] in {"desktop", "the desktop", "my desktop"}:
            return _find_child_dir_case_insensitive(desktop_path, parts[1])

    if cleaned in {"desktop", "the desktop", "my desktop"}:
        return desktop_path.resolve() if desktop_path.is_dir() else None
    if cleaned in {"downloads", "the downloads", "my downloads"}:
        return _find_child_dir_case_insensitive(home, "Downloads")
    if cleaned in {"documents", "the documents", "my documents"}:
        return _find_child_dir_case_insensitive(home, "Documents")
    if cleaned in {"music", "my music"}:
        # Check Desktop/Music first, then user Music folder.
        desk_music = _find_child_dir_case_insensitive(desktop_path, "Music")
        if desk_music is not None:
            return desk_music
        return _find_child_dir_case_insensitive(home, "Music")
    if cleaned in {"videos", "my videos"}:
        return _find_child_dir_case_insensitive(home, "Videos")
    if cleaned in {"pictures", "my pictures"}:
        return _find_child_dir_case_insensitive(home, "Pictures")

    # Check immediate child under Desktop, then under user home.
    desk_child = _find_child_dir_case_insensitive(desktop_path, cleaned)
    if desk_child is not None:
        return desk_child

    home_child = _find_child_dir_case_insensitive(home, cleaned)
    if home_child is not None:
        return home_child

    # Try explicit direct absolute path.
    cand = Path(raw_target)
    if cand.is_absolute() and cand.is_dir():
        return cand.resolve()
    return None


class DesktopController:
    """Controls opening folders, Desktop, and updating the filesystem context."""

    def __init__(
        self,
        window_controller: WindowController | None = None,
        state: ComputerState | None = None,
    ) -> None:
        self.window_controller = window_controller or default_window_controller
        self.state = state or default_computer_state

    def resolve_folder_path(self, target: str, parent: str | None = None) -> Path | None:
        """Resolve folder path with optional parent directory constraint."""
        return resolve_folder_path(target, parent=parent)

    def open_desktop(self) -> dict[str, Any]:
        """Open Windows File Explorer to the user's Desktop."""
        desktop_path = get_actual_desktop_path()
        return self.open_folder(str(desktop_path), display_name="Desktop")

    def open_folder(
        self, folder_path_or_name: str, display_name: str | None = None, parent: str | None = None
    ) -> dict[str, Any]:
        """Open Windows File Explorer to target folder, verify window, and update state."""
        resolved = resolve_folder_path(folder_path_or_name, parent=parent)
        if not resolved or not resolved.is_dir():
            return {
                "success": False,
                "action": "open_folder",
                "target": folder_path_or_name,
                "error": f"Folder '{folder_path_or_name}' does not exist on this machine.",
            }

        name = display_name or resolved.name or "Folder"

        # Launch File Explorer targeted to this path
        try:
            os.startfile(str(resolved))
        except Exception as exc:  # noqa: BLE001
            try:
                subprocess.Popen(["explorer.exe", str(resolved)])
            except Exception as shell_exc:  # noqa: BLE001
                return {
                    "success": False,
                    "action": "open_folder",
                    "target": str(resolved),
                    "error": f"Failed to open explorer for {resolved}: {exc} / {shell_exc}",
                }

        # Verify Explorer window or focus
        time.sleep(0.4)
        win = self.window_controller.find_window_by_title(name)
        if not win:
            win = self.window_controller.find_window_by_title("explorer")
        if win:
            self.window_controller.focus_window(win["hwnd"])

        # Update computer state with authoritative filesystem context
        self.state.update(
            active_application="File Explorer",
            active_window_id=win["window_id"] if win else None,
            active_window_title=win["title"] if win else f"File Explorer - {name}",
            current_directory=str(resolved),
            last_action="open_folder",
        )

        # Deactivate active web context so File Explorer state is authoritative
        if hasattr(self.state, "web_context") and self.state.web_context:
            self.state.web_context.page = None
            self.state.web_context.current_list.clear()
            self.state.web_context.ordinal_basis = None

        logger.info("updated computer state: current_directory=%s", resolved)
        return {
            "success": True,
            "action": "open_folder",
            "folder": name,
            "directory": str(resolved),
            "window_id": win["window_id"] if win else None,
            "message": f"{name} is open. What would you like me to do?",
        }

    def get_current_directory(self) -> str:
        """Get the current authoritative directory."""
        return self.state.current_directory


default_desktop_controller = DesktopController()

__all__ = ["DesktopController", "default_desktop_controller", "get_actual_desktop_path"]
