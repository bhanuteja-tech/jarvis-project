"""Structured tool schemas and definitions for the JARVIS Autonomous Computer Agent.

Guarantees:
1. Declarative specifications with typed inputs, preconditions, risk levels,
   and verification strategies.
2. The LLM only receives these structured primitives — NO raw shell, PowerShell, or eval access.
3. High-risk operations (e.g., send_message) declare `requires_confirmation = True`.
4. Domain separation: ONLY computer-domain tools are registered here.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

RiskLevel = Literal["low", "medium", "high"]


class SideEffectLevel(StrEnum):
    READ_ONLY = "READ_ONLY"
    REVERSIBLE = "REVERSIBLE"
    EXTERNAL_SIDE_EFFECT = "EXTERNAL_SIDE_EFFECT"


@dataclass
class ComputerToolDefinition:
    """Metadata and parameter schema for an agent computer tool."""

    name: str
    description: str
    parameters: dict[str, Any]
    required_parameters: list[str]
    risk_level: RiskLevel = "low"
    side_effect_level: SideEffectLevel = SideEffectLevel.REVERSIBLE
    requires_confirmation: bool = False
    verification_strategy: str = "active_state"
    domain: Literal["computer"] = "computer"

    def to_openai_schema(self) -> dict[str, Any]:
        """Convert to OpenAI / Ollama standard tool calling schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": self.parameters,
                    "required": self.required_parameters,
                },
            },
        }

    def to_gemini_schema(self) -> dict[str, Any]:
        """Convert to Google Gemini function declaration schema."""
        gemini_type_map = {
            "string": "STRING",
            "number": "NUMBER",
            "integer": "INTEGER",
            "boolean": "BOOLEAN",
            "array": "ARRAY",
            "object": "OBJECT",
        }
        properties = {}
        for p_name, p_spec in self.parameters.items():
            prop: dict[str, Any] = {
                "type": gemini_type_map.get(p_spec.get("type", "string"), "STRING"),
                "description": p_spec.get("description", ""),
            }
            if "enum" in p_spec:
                prop["enum"] = p_spec["enum"]
            properties[p_name] = prop

        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "OBJECT",
                "properties": properties,
                "required": self.required_parameters,
            },
        }


# ---------------------------------------------------------------------------
# Registry of 21+ Structured Computer Tools
# ---------------------------------------------------------------------------

COMPUTER_TOOL_DEFINITIONS: list[ComputerToolDefinition] = [
    # 1. Application Control
    ComputerToolDefinition(
        name="open_application",
        description=(
            "Launch an application by name (e.g., 'Google Chrome', 'File Explorer', 'VS Code')."
        ),
        parameters={
            "application": {
                "type": "string",
                "description": (
                    "Name of the application to open, e.g. 'Google Chrome', 'WhatsApp'."
                ),
            },
        },
        required_parameters=["application"],
        risk_level="low",
        verification_strategy="process_and_window",
    ),
    ComputerToolDefinition(
        name="focus_application",
        description="Bring an existing open application window to the foreground.",
        parameters={
            "application": {
                "type": "string",
                "description": "Name or title substring of the window to bring to the foreground.",
            },
        },
        required_parameters=["application"],
        risk_level="low",
        verification_strategy="active_window",
    ),
    ComputerToolDefinition(
        name="close_application",
        description="Close an open application gracefully.",
        parameters={
            "application": {
                "type": "string",
                "description": "Name of the application or window title to close.",
            },
        },
        required_parameters=["application"],
        risk_level="medium",
        verification_strategy="process_closed",
    ),

    # 2. Filesystem Control
    ComputerToolDefinition(
        name="open_folder",
        description=(
            "Open a folder in Windows File Explorer (e.g., 'Desktop', 'Music', 'Downloads')."
        ),
        parameters={
            "path": {
                "type": "string",
                "description": (
                    "Path or folder name like 'Desktop', 'Music', 'Downloads', or subfolder."
                ),
            },
        },
        required_parameters=["path"],
        risk_level="low",
        verification_strategy="filesystem_directory",
    ),
    ComputerToolDefinition(
        name="list_directory",
        description=(
            "List actual files and folders inside a directory. Observes real filesystem state."
        ),
        parameters={
            "directory": {
                "type": "string",
                "description": (
                    "Folder path to list. Defaults to the current active directory if omitted."
                ),
            },
            "item_type": {
                "type": "string",
                "enum": ["all", "folder", "file"],
                "description": "Filter by 'folder', 'file', or 'all'. Defaults to 'all'.",
            },
        },
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="listing_obtained",
    ),
    ComputerToolDefinition(
        name="count_directory_items",
        description=(
            "Count how many folders or files exist inside a directory from real filesystem entries."
        ),
        parameters={
            "directory": {
                "type": "string",
                "description": (
                    "Folder to inspect. Defaults to current active directory if omitted."
                ),
            },
            "item_type": {
                "type": "string",
                "enum": ["folder", "file", "all"],
                "description": (
                    "Type of item to count: 'folder', 'file', or 'all'. Defaults to 'folder'."
                ),
            },
        },
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="count_calculated",
    ),
    ComputerToolDefinition(
        name="search_files",
        description="Search for files by filename pattern or query on the filesystem.",
        parameters={
            "query": {
                "type": "string",
                "description": "Filename pattern to search for, e.g. 'resume.pdf', '*.docx'.",
            },
            "directory": {
                "type": "string",
                "description": (
                    "Starting directory for the search. Defaults to home directory / Desktop."
                ),
            },
        },
        required_parameters=["query"],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="search_completed",
    ),
    ComputerToolDefinition(
        name="open_file",
        description="Open a file using its default associated Windows application.",
        parameters={
            "path": {
                "type": "string",
                "description": "Full path to the file to open.",
            },
        },
        required_parameters=["path"],
        risk_level="low",
        verification_strategy="process_and_window",
    ),

    # 3. Browser Automation
    ComputerToolDefinition(
        name="open_browser",
        description="Launch or focus the web browser.",
        parameters={
            "url": {
                "type": "string",
                "description": "Optional URL to open on launch. Defaults to homepage.",
            },
            "browser": {
                "type": "string",
                "description": "Browser name if specific (e.g. 'Google Chrome', 'Microsoft Edge').",
            },
        },
        required_parameters=[],
        risk_level="low",
        verification_strategy="process_and_window",
    ),
    ComputerToolDefinition(
        name="browser_navigate",
        description=(
            "Navigate browser to a URL (e.g. 'https://www.youtube.com/'). Reuses existing tab."
        ),
        parameters={
            "url": {
                "type": "string",
                "description": "Full URL to open.",
            },
            "browser": {
                "type": "string",
                "description": (
                    "Browser to use (e.g. 'Google Chrome'). Defaults to active browser or default."
                ),
            },
            "reuse_tab": {
                "type": "boolean",
                "description": (
                    "Whether to reuse an existing compatible tab instead of creating a new one."
                ),
            },
        },
        required_parameters=["url"],
        risk_level="low",
        verification_strategy="browser_url",
    ),
    ComputerToolDefinition(
        name="browser_search",
        description="Perform a search on a specific web platform (e.g., YouTube search).",
        parameters={
            "query": {
                "type": "string",
                "description": "The search term, e.g. 'LangGraph'.",
            },
            "site": {
                "type": "string",
                "enum": ["youtube", "google", "github"],
                "description": "Platform to search on. Defaults to 'google'.",
            },
            "browser": {
                "type": "string",
                "description": "Browser name if specific.",
            },
        },
        required_parameters=["query"],
        risk_level="low",
        verification_strategy="search_results_page",
    ),
    ComputerToolDefinition(
        name="browser_back",
        description="Navigate back in the active browser's history.",
        parameters={
            "browser": {
                "type": "string",
                "description": "Browser name if specific.",
            },
        },
        required_parameters=[],
        risk_level="low",
        verification_strategy="url_changed",
    ),
    ComputerToolDefinition(
        name="browser_forward",
        description="Navigate forward in the active browser's history.",
        parameters={
            "browser": {
                "type": "string",
                "description": "Browser name if specific.",
            },
        },
        required_parameters=[],
        risk_level="low",
        verification_strategy="url_changed",
    ),
    ComputerToolDefinition(
        name="browser_new_tab",
        description="Open a new browser tab, optionally navigating to an initial URL.",
        parameters={
            "url": {
                "type": "string",
                "description": "Optional initial URL.",
            },
            "browser": {
                "type": "string",
                "description": "Browser name if specific.",
            },
        },
        required_parameters=[],
        risk_level="low",
        verification_strategy="new_tab_active",
    ),
    ComputerToolDefinition(
        name="browser_close_tab",
        description="Close the currently active or specified browser tab.",
        parameters={
            "identifier": {
                "type": "string",
                "description": "Tab title or URL substring to close. Closes active tab if omitted.",
            },
        },
        required_parameters=[],
        risk_level="low",
        verification_strategy="tab_closed",
    ),
    ComputerToolDefinition(
        name="browser_switch_tab",
        description="Switch to an open browser tab matching an identifier or title.",
        parameters={
            "identifier": {
                "type": "string",
                "description": "Tab title, URL fragment, or ordinal index.",
            },
        },
        required_parameters=["identifier"],
        risk_level="low",
        verification_strategy="tab_active",
    ),
    ComputerToolDefinition(
        name="browser_get_state",
        description=(
            "Extract active browser state: URL, page title, and visible interactive items/videos."
        ),
        parameters={},
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="state_captured",
    ),
    ComputerToolDefinition(
        name="browser_click",
        description=(
            "Click an element on active browser webpage by target descriptor or 1-based ordinal."
        ),
        parameters={
            "target": {
                "type": "string",
                "description": "Description, text, URL, or CSS selector of the item to click.",
            },
            "ordinal": {
                "type": "integer",
                "description": (
                    "1-based ordinal index of the item from the observed list (e.g. 3)."
                ),
            },
        },
        required_parameters=["target"],
        risk_level="low",
        verification_strategy="dom_or_url_updated",
    ),
    ComputerToolDefinition(
        name="browser_type",
        description="Type text into an input field on the active browser webpage.",
        parameters={
            "target": {
                "type": "string",
                "description": "Field description, placeholder, or selector.",
            },
            "text": {
                "type": "string",
                "description": "Text to type into the field.",
            },
        },
        required_parameters=["target", "text"],
        risk_level="low",
        verification_strategy="input_filled",
    ),

    # 4. OS & UI Interaction
    ComputerToolDefinition(
        name="ui_click",
        description="Click a native desktop UI button or element by name.",
        parameters={
            "target": {
                "type": "string",
                "description": "Name or accessible label of the UI element.",
            },
            "ordinal": {
                "type": "integer",
                "description": "1-based index if multiple matching elements exist.",
            },
        },
        required_parameters=["target"],
        risk_level="medium",
        verification_strategy="ui_state_changed",
    ),
    ComputerToolDefinition(
        name="ui_type",
        description="Type text into the currently focused desktop UI element.",
        parameters={
            "text": {
                "type": "string",
                "description": "Text string to enter.",
            },
            "target": {
                "type": "string",
                "description": "Optional name of target element.",
            },
        },
        required_parameters=["text"],
        risk_level="medium",
        verification_strategy="text_entered",
    ),
    ComputerToolDefinition(
        name="ui_press",
        description=(
            "Simulate pressing a keyboard shortcut or key (e.g. 'enter', 'tab', 'escape')."
        ),
        parameters={
            "key": {
                "type": "string",
                "description": (
                    "Key or shortcut combination to press, e.g. 'enter', 'esc', 'backspace'."
                ),
            },
        },
        required_parameters=["key"],
        risk_level="low",
        verification_strategy="key_dispatched",
    ),
    ComputerToolDefinition(
        name="screen_observe",
        description="Capture current screen state, active window, and visible elements.",
        parameters={},
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="active_state",
    ),
    ComputerToolDefinition(
        name="get_active_window",
        description="Query the OS for the currently focused foreground window title and process.",
        parameters={},
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="window_info",
    ),
    ComputerToolDefinition(
        name="get_computer_state",
        description=(
            "Capture authoritative computer state: active app, window, directory, browser URL."
        ),
        parameters={},
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="state_info",
    ),

    # 5. Messaging with External Side-Effect Safety
    ComputerToolDefinition(
        name="prepare_message",
        description="Draft a message to a recipient in WhatsApp or email without sending.",
        parameters={
            "recipient": {
                "type": "string",
                "description": "Recipient contact name or phone number, e.g. 'Lohit'.",
            },
            "message": {
                "type": "string",
                "description": "Body text of the message.",
            },
            "platform": {
                "type": "string",
                "enum": ["whatsapp", "email"],
                "description": "Platform to use. Defaults to 'whatsapp'.",
            },
        },
        required_parameters=["recipient", "message"],
        risk_level="high",
        side_effect_level=SideEffectLevel.EXTERNAL_SIDE_EFFECT,
        requires_confirmation=True,
        verification_strategy="message_drafted",
    ),
    ComputerToolDefinition(
        name="send_message",
        description=(
            "Send an external message to a recipient. REQUIRES CONFIRMATION before execution."
        ),
        parameters={
            "recipient": {
                "type": "string",
                "description": "Recipient contact name, e.g. 'Lohit'.",
            },
            "message": {
                "type": "string",
                "description": "Message content to transmit.",
            },
            "platform": {
                "type": "string",
                "enum": ["whatsapp", "email"],
                "description": "Platform to send through.",
            },
        },
        required_parameters=["recipient", "message"],
        risk_level="high",
        side_effect_level=SideEffectLevel.EXTERNAL_SIDE_EFFECT,
        requires_confirmation=True,
        verification_strategy="message_sent",
    ),
    # -----------------------------------------------------------------------
    # Phase A: Full OS Primitives (Input, Windows, System, Clipboard, Safe FS)
    # -----------------------------------------------------------------------
    ComputerToolDefinition(
        name="mouse_move",
        description="Move the mouse cursor to pixel or normalized [0..1000] coordinates.",
        parameters={
            "x": {"type": "number", "description": "Horizontal coordinate."},
            "y": {"type": "number", "description": "Vertical coordinate."},
            "normalized": {"type": "boolean", "description": "If true, interpret coords in [0..1000]."},
            "monitor_index": {"type": "integer", "description": "Target monitor index (0-based)."},
        },
        required_parameters=["x", "y"],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="mouse_click",
        description="Click the mouse (left/right/middle, 1-3 clicks) at optional coordinates.",
        parameters={
            "x": {"type": "number", "description": "Optional horizontal coordinate."},
            "y": {"type": "number", "description": "Optional vertical coordinate."},
            "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "Mouse button."},
            "clicks": {"type": "integer", "description": "Click count (1=single, 2=double)."},
            "normalized": {"type": "boolean", "description": "If true, interpret coords in [0..1000]."},
            "monitor_index": {"type": "integer", "description": "Target monitor index (0-based)."},
        },
        required_parameters=[],
        risk_level="medium",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="mouse_drag",
        description="Drag the mouse smoothly from (x1, y1) to (x2, y2).",
        parameters={
            "x1": {"type": "number", "description": "Start X."},
            "y1": {"type": "number", "description": "Start Y."},
            "x2": {"type": "number", "description": "End X."},
            "y2": {"type": "number", "description": "End Y."},
            "button": {"type": "string", "enum": ["left", "right"], "description": "Button held during drag."},
            "normalized": {"type": "boolean", "description": "If true, interpret coords in [0..1000]."},
            "monitor_index": {"type": "integer", "description": "Target monitor index (0-based)."},
        },
        required_parameters=["x1", "y1", "x2", "y2"],
        risk_level="medium",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="mouse_scroll",
        description="Scroll vertically (positive=up, negative=down) or horizontally.",
        parameters={
            "amount": {"type": "integer", "description": "Scroll wheel steps (-20..20)."},
            "horizontal": {"type": "boolean", "description": "Scroll horizontally instead of vertically."},
            "x": {"type": "number", "description": "Optional X to move cursor before scrolling."},
            "y": {"type": "number", "description": "Optional Y to move cursor before scrolling."},
            "normalized": {"type": "boolean", "description": "If true, interpret coords in [0..1000]."},
        },
        required_parameters=["amount"],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="type_text",
        description="Type Unicode text into the currently focused control (max 2000 chars).",
        parameters={
            "text": {"type": "string", "description": "Exact text to type."},
        },
        required_parameters=["text"],
        risk_level="medium",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="press_key",
        description="Press and release a single keyboard key (e.g. 'enter', 'tab', 'esc').",
        parameters={
            "key": {"type": "string", "description": "Canonical key name."},
        },
        required_parameters=["key"],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="hotkey",
        description="Press a keyboard shortcut chord (e.g. ['ctrl', 's']). Dangerous combos are blocked or confirmed.",
        parameters={
            "keys": {"type": "array", "description": "List of key names to press together."},
        },
        required_parameters=["keys"],
        risk_level="medium",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="list_windows",
        description="List all visible open desktop windows.",
        parameters={},
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="move_resize_window",
        description="Move and resize a window by title substring or 'active'.",
        parameters={
            "window": {"type": "string", "description": "Window title substring or 'active'."},
            "x": {"type": "integer", "description": "Left pixel coordinate."},
            "y": {"type": "integer", "description": "Top pixel coordinate."},
            "width": {"type": "integer", "description": "Width in pixels."},
            "height": {"type": "integer", "description": "Height in pixels."},
        },
        required_parameters=["window", "x", "y", "width", "height"],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="snap_window",
        description="Snap a window to left, right, top, bottom, center, maximize, minimize, or restore.",
        parameters={
            "window": {"type": "string", "description": "Window title substring or 'active'."},
            "position": {
                "type": "string",
                "enum": ["left", "right", "top", "bottom", "center", "maximize", "minimize", "restore"],
                "description": "Target snap layout.",
            },
            "monitor_index": {"type": "integer", "description": "Target monitor index (0-based)."},
        },
        required_parameters=["window", "position"],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="get_system_status",
        description="Inspect CPU, RAM, disk, battery, monitor, and dark-mode status.",
        parameters={},
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="get_volume",
        description="Read current speaker volume and mute state.",
        parameters={},
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="set_volume",
        description="Set master speaker volume between 0 and 100.",
        parameters={
            "level": {"type": "integer", "description": "Volume percentage (0..100)."},
        },
        required_parameters=["level"],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="toggle_mute",
        description="Mute, unmute, or toggle system audio.",
        parameters={
            "muted": {"type": "boolean", "description": "Optional explicit mute state."},
        },
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="set_dark_mode",
        description="Turn Windows dark mode on or off.",
        parameters={
            "enabled": {"type": "boolean", "description": "True for dark mode, False for light mode."},
        },
        required_parameters=["enabled"],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="clipboard_read",
        description="Read text from the system clipboard (redacts likely API secrets).",
        parameters={},
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="clipboard_write",
        description="Copy text to the system clipboard.",
        parameters={
            "text": {"type": "string", "description": "Text to place on the clipboard."},
        },
        required_parameters=["text"],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="create_folder",
        description="Create a new folder in a safe user location.",
        parameters={
            "path": {"type": "string", "description": "Folder path to create."},
        },
        required_parameters=["path"],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="create_text_file",
        description="Create a UTF-8 text file safely (refuses silent overwrite).",
        parameters={
            "path": {"type": "string", "description": "File path to create."},
            "content": {"type": "string", "description": "Text content to write."},
            "overwrite": {"type": "boolean", "description": "Allow replacing an existing file."},
        },
        required_parameters=["path"],
        risk_level="medium",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="rename_path",
        description="Rename a file or folder within its parent directory.",
        parameters={
            "path": {"type": "string", "description": "Existing file or folder path."},
            "new_name": {"type": "string", "description": "New filename (no slashes)."},
        },
        required_parameters=["path", "new_name"],
        risk_level="medium",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="move_path",
        description="Move a file or folder into another directory without overwriting.",
        parameters={
            "path": {"type": "string", "description": "Source file or folder path."},
            "destination_dir": {"type": "string", "description": "Target directory path."},
        },
        required_parameters=["path", "destination_dir"],
        risk_level="medium",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="copy_path",
        description="Copy a file or folder into another directory without overwriting.",
        parameters={
            "path": {"type": "string", "description": "Source file or folder path."},
            "destination_dir": {"type": "string", "description": "Target directory path."},
        },
        required_parameters=["path", "destination_dir"],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="trash_path",
        description="Move a file or folder safely to the Recycle Bin / Trash (never permanently deletes).",
        parameters={
            "path": {"type": "string", "description": "File or folder path to move to Recycle Bin."},
        },
        required_parameters=["path"],
        risk_level="medium",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="lock_screen",
        description="Lock the workstation screen. REQUIRES CONFIRMATION.",
        parameters={},
        required_parameters=[],
        risk_level="high",
        side_effect_level=SideEffectLevel.EXTERNAL_SIDE_EFFECT,
        requires_confirmation=True,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="power_action",
        description="Sleep, restart, or shut down the computer. REQUIRES CONFIRMATION.",
        parameters={
            "action": {
                "type": "string",
                "enum": ["sleep", "restart", "shutdown"],
                "description": "Power action to perform.",
            },
        },
        required_parameters=["action"],
        risk_level="high",
        side_effect_level=SideEffectLevel.EXTERNAL_SIDE_EFFECT,
        requires_confirmation=True,
        verification_strategy="tool_success",
    ),
    # -----------------------------------------------------------------------
    # Phase B: Accessibility-First UI Grounding (Windows UIA Indexed Tree)
    # -----------------------------------------------------------------------
    ComputerToolDefinition(
        name="inspect_ui",
        description="Inspect interactive UI controls in the active or named window as an indexed element list [1..N]. Password values are redacted.",
        parameters={
            "window": {"type": "string", "description": "Optional window title substring or 'active'."},
            "max_elements": {"type": "integer", "description": "Maximum interactive elements to return (1..150)."},
            "max_depth": {"type": "integer", "description": "Maximum accessibility tree depth (1..12)."},
            "filter_text": {"type": "string", "description": "Optional substring to filter element names or roles."},
        },
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="click_element",
        description="Click or invoke an interactive UI element by indexed element_id (from inspect_ui) or name/role.",
        parameters={
            "element_id": {"type": "integer", "description": "Indexed element ID from the latest inspect_ui call."},
            "name": {"type": "string", "description": "Optional control name substring fallback."},
            "role": {"type": "string", "description": "Optional control role filter (e.g. button, tab, link)."},
        },
        required_parameters=[],
        risk_level="medium",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="type_into_element",
        description="Type text into an indexed UI input element. Password/sensitive fields require explicit confirmation.",
        parameters={
            "element_id": {"type": "integer", "description": "Indexed element ID from inspect_ui."},
            "name": {"type": "string", "description": "Optional input label substring fallback."},
            "text": {"type": "string", "description": "Text to type into the field."},
            "clear_first": {"type": "boolean", "description": "Clear existing text before typing."},
            "press_enter": {"type": "boolean", "description": "Press Enter after typing."},
        },
        required_parameters=["text"],
        risk_level="medium",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="set_toggle",
        description="Toggle or set a checkbox/switch UI element by element_id or name.",
        parameters={
            "element_id": {"type": "integer", "description": "Indexed element ID from inspect_ui."},
            "name": {"type": "string", "description": "Optional toggle name substring fallback."},
            "state": {"type": "boolean", "description": "Desired on/off state (omit to toggle)."},
        },
        required_parameters=[],
        risk_level="medium",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="read_ui_text",
        description="Read text/value from an indexed UI element (password fields always return [REDACTED]).",
        parameters={
            "element_id": {"type": "integer", "description": "Indexed element ID from inspect_ui."},
            "name": {"type": "string", "description": "Optional element name substring fallback."},
        },
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="tool_success",
    ),
    # -----------------------------------------------------------------------
    # Phase C: Fast In-Memory Screen Perception & Differential Verification
    # -----------------------------------------------------------------------
    ComputerToolDefinition(
        name="capture_screen_frame",
        description="Capture an in-memory JPEG screen frame with frame-diff metadata and sensitive-window protection (never writes to disk).",
        parameters={
            "monitor_index": {"type": "integer", "description": "Target monitor index (0-based)."},
            "max_width": {"type": "integer", "description": "Maximum output width in pixels (default 1280)."},
            "quality": {"type": "integer", "description": "JPEG quality (30..95)."},
            "include_som": {"type": "boolean", "description": "Draw numbered Set-of-Mark boxes from UIA snapshot."},
        },
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="describe_screen",
        description="Capture the current screen in memory and describe/answer questions using local Ollama vision (minicpm-v4.6) or configured cloud vision. Sensitive screens are blocked automatically.",
        parameters={
            "prompt": {"type": "string", "description": "Question to answer about what is visible on screen."},
            "include_som": {"type": "boolean", "description": "Include numbered Set-of-Mark boxes from UIA snapshot."},
            "privacy_mode": {
                "type": "string",
                "enum": ["local_only", "hybrid", "cloud_fast"],
                "description": "Vision privacy mode (defaults to session preference or local Ollama).",
            },
        },
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="set_video_quality",
        description="Switch YouTube player resolution (e.g. '2160p', '4K', '1440p', '1080p', '720p') via Playwright DOM Settings menu and report the actual selected option.",
        parameters={
            "quality": {"type": "string", "description": "Target resolution such as '1080p', '4K', '2160p', '720p'."},
        },
        required_parameters=["quality"],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="extract_page_items",
        description="Extract visible videos, courses, or links from the active Playwright browser page with ordinal numbers.",
        parameters={
            "max_items": {"type": "integer", "description": "Maximum number of items to extract (1..30)."},
        },
        required_parameters=[],
        risk_level="low",
        side_effect_level=SideEffectLevel.READ_ONLY,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="open_youtube_channel",
        description="Open a YouTube channel in Playwright Chromium and list its latest videos/courses.",
        parameters={
            "channel": {"type": "string", "description": "YouTube channel handle (e.g. 'Fireship', '@3Blue1Brown')."},
        },
        required_parameters=["channel"],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="open_youtube_video",
        description="Resolve the top real YouTube video matching a query and open its watch URL.",
        parameters={
            "query": {"type": "string", "description": "Search query for the YouTube video to open."},
        },
        required_parameters=["query"],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="reveal_in_explorer",
        description="Open File Explorer and highlight the specified file.",
        parameters={
            "path": {"type": "string", "description": "Path to the file to highlight in File Explorer."},
        },
        required_parameters=["path"],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="open_in_vscode",
        description="Open an existing safe file or folder directly in Microsoft Visual Studio Code.",
        parameters={
            "path": {"type": "string", "description": "Path to file or folder to open in VS Code."},
        },
        required_parameters=["path"],
        risk_level="low",
        side_effect_level=SideEffectLevel.REVERSIBLE,
        verification_strategy="tool_success",
    ),
    ComputerToolDefinition(
        name="run_python_script",
        description="Execute an existing safe .py file with shell=False and bounded timeout (confirmation-gated).",
        parameters={
            "path": {"type": "string", "description": "Path to existing .py script file."},
            "args": {"type": "array", "description": "Optional CLI string arguments."},
            "timeout_seconds": {"type": "number", "description": "Timeout (1-30s, default 10s)."},
        },
        required_parameters=["path"],
        risk_level="high",
        side_effect_level=SideEffectLevel.EXTERNAL_SIDE_EFFECT,
        verification_strategy="tool_success",
    ),
]

COMPUTER_TOOLS_BY_NAME: dict[str, ComputerToolDefinition] = {
    t.name: t for t in COMPUTER_TOOL_DEFINITIONS
}


def get_openai_tool_schemas() -> list[dict[str, Any]]:
    """Return all computer tools formatted as OpenAI / Ollama tool schemas."""
    return [t.to_openai_schema() for t in COMPUTER_TOOL_DEFINITIONS]


class ComputerToolRegistry:
    """Authoritative registry for controlled computer tools.

    Guarantees:
    - No arbitrary shell or subprocess execution exposed.
    - Explicit classification of side effects (READ_ONLY, REVERSIBLE, EXTERNAL_SIDE_EFFECT).
    - Hard domain isolation strictly for Computer Control.
    """

    def __init__(self, tools: list[ComputerToolDefinition] | None = None) -> None:
        self._tools: dict[str, ComputerToolDefinition] = {
            t.name: t for t in (tools or COMPUTER_TOOL_DEFINITIONS)
        }

    def get(self, name: str) -> ComputerToolDefinition | None:
        return self._tools.get(name)

    def is_allowed(self, name: str) -> bool:
        return name in self._tools

    def get_side_effect_level(self, name: str) -> SideEffectLevel:
        tool = self.get(name)
        return tool.side_effect_level if tool else SideEffectLevel.REVERSIBLE

    def requires_confirmation(self, name: str) -> bool:
        tool = self.get(name)
        return tool.requires_confirmation if tool else False

    def list_tools(self) -> list[ComputerToolDefinition]:
        return list(self._tools.values())

    def get_schemas(self) -> list[dict[str, Any]]:
        return [t.to_openai_schema() for t in self._tools.values()]

    def get_gemini_declarations(self) -> list[dict[str, Any]]:
        return [t.to_gemini_schema() for t in self._tools.values()]


def get_gemini_tool_declarations() -> list[dict[str, Any]]:
    """Return all computer tools formatted as Google Gemini function declarations."""
    return [t.to_gemini_schema() for t in COMPUTER_TOOL_DEFINITIONS]


default_computer_tool_registry = ComputerToolRegistry()

__all__ = [
    "SideEffectLevel",
    "ComputerToolDefinition",
    "COMPUTER_TOOL_DEFINITIONS",
    "COMPUTER_TOOLS_BY_NAME",
    "get_openai_tool_schemas",
    "get_gemini_tool_declarations",
    "ComputerToolRegistry",
    "default_computer_tool_registry",
]

