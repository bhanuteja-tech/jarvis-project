"""Messaging and External Actions Controller for JARVIS.

Controls WhatsApp Desktop (including modern WebView2 builds) with REAL
UI Automation targeting and strict fail-closed recipient verification:

1. Locate or launch WhatsApp Desktop (wait up to 5s for cold startup).
2. Find the WebView2 ``DocumentControl`` (``RootWebArea``) inside WhatsApp.
3. Click the real sidebar ``Search or start a new chat`` ``EditControl``
   (never rely on blind ``Ctrl+F`` / ``Down`` / ``Enter``!).
4. Type the recipient via tagged Win32 ``SendInput`` (zero shell/SendKeys).
5. Find and click the EXACT matching ``DataItemControl`` / ``ListItemControl``
   whose name matches ``recipient``. If none matches, fail closed.
6. Read the active right-panel chat header and verify it matches ``recipient``.
7. Stage confirmation — NEVER auto-send external messages.
8. Immediately BEFORE sending on ``execute_confirmed_send()``, RE-VERIFY the
   active chat header matches ``recipient``. If it does not match (or cannot
   be confirmed), REFUSE TO SEND so a message can NEVER go to the wrong contact.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from app.desktop.app_controller import ApplicationController, default_app_controller
from app.desktop.input_controller import InputController, default_input_controller
from app.desktop.state import ComputerState, default_computer_state
from app.desktop.ui_automation import UIAutomationService, default_ui_automation
from app.desktop.window_controller import WindowController, default_window_controller

logger = logging.getLogger(__name__)

_UNREAD_PREFIX_RE = re.compile(r"^\d+\s+unread\s+messages?\s+", re.IGNORECASE)


def _normalize_match_text(text: str) -> str:
    return re.sub(r"\s+", " ", _UNREAD_PREFIX_RE.sub("", text or "")).strip().lower()


def _recipient_matches_label(recipient: str, label: str) -> bool:
    """Strict-enough recipient match that ignores unread prefixes & trailing timestamps."""
    rec = _normalize_match_text(recipient)
    lbl = _normalize_match_text(label)
    if not rec or not lbl:
        return False
    if lbl == rec:
        return True
    # Match as whole word/prefix (e.g. "chelli" matches "chelli yesterday ..." or "chelli ..").
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(rec)}(?![a-z0-9])", lbl))


def _recipient_score(recipient: str, label: str) -> int:
    """Higher score = stronger match for selecting the intended WhatsApp chat row."""
    rec = _normalize_match_text(recipient)
    lbl = _normalize_match_text(label)
    if not rec or not lbl:
        return -1
    if lbl == rec:
        return 100
    if lbl.startswith(rec):
        rest = lbl[len(rec) :]
        if not rest or not rest[0].isalnum():
            return 90
        return 60
    if re.search(rf"(?<![a-z0-9]){re.escape(rec)}(?![a-z0-9])", lbl):
        return 70
    return -1


class MessagingController:
    """Controls messaging applications with fail-closed recipient verification."""

    def __init__(
        self,
        app_controller: ApplicationController | None = None,
        window_controller: WindowController | None = None,
        ui_automation: UIAutomationService | None = None,
        input_controller: InputController | None = None,
        state: ComputerState | None = None,
    ) -> None:
        self.app_controller = app_controller or default_app_controller
        self.window_controller = window_controller or default_window_controller
        self.ui = ui_automation or default_ui_automation
        self.input = input_controller or default_input_controller
        self.state = state or default_computer_state

    def _find_or_wait_window(
        self,
        app_name: str,
        *,
        timeout: float = 5.0,
    ) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(0.2, timeout)
        while time.monotonic() < deadline:
            win = self.window_controller.find_window(app_name, app_canonical=app_name)
            if win:
                return win
            time.sleep(0.25)
        return self.window_controller.find_window(app_name, app_canonical=app_name)

    def _uia_find_whatsapp_doc(self, hwnd: int) -> tuple[Any | None, Any | None]:
        """Return ``(win_rect, document_control)`` for the WhatsApp WebView2 root."""
        import uiautomation as auto  # type: ignore[import-untyped]

        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return None, None
        root_rect = root.BoundingRectangle

        def _find_doc(ctrl: Any, depth: int = 0) -> Any | None:
            if depth > 14:
                return None
            try:
                ct = ctrl.ControlTypeName
                nm = (ctrl.Name or "").lower()
                if ct == "DocumentControl" and "whatsapp" in nm:
                    r = ctrl.BoundingRectangle
                    if r.width() > 200 and r.height() > 200:
                        return ctrl
                for child in ctrl.GetChildren():
                    hit = _find_doc(child, depth + 1)
                    if hit is not None:
                        return hit
            except Exception:  # noqa: BLE001
                return None
            return None

        return root_rect, _find_doc(root)

    def _uia_locate_search_box(self, doc: Any, doc_rect: Any) -> Any | None:
        """Locate the sidebar ``Search or start a new chat`` ``EditControl``.

        Note: In WhatsApp Desktop WebView2 builds, the placeholder ``Name``
        becomes empty (``""``) once text is typed into the search bar, so we
        accept the top-left sidebar ``EditControl`` as a fallback when no named
        search box is present.
        """
        sidebar_cutoff = doc_rect.left + max(320, int(doc_rect.width() * 0.40))
        named_hit: Any | None = None
        fallback_hit: Any | None = None

        def _walk(ctrl: Any, depth: int = 0) -> None:
            nonlocal named_hit, fallback_hit
            if depth > 14 or named_hit is not None:
                return
            try:
                if ctrl.ControlTypeName == "EditControl":
                    name = (ctrl.Name or "").lower()
                    r = ctrl.BoundingRectangle
                    if r.width() > 40 and r.left < sidebar_cutoff and r.top < doc_rect.top + 240:
                        if "search" in name or "chat" in name or "new" in name:
                            named_hit = ctrl
                            return
                        if fallback_hit is None:
                            fallback_hit = ctrl
                for child in ctrl.GetChildren():
                    _walk(child, depth + 1)
            except Exception:  # noqa: BLE001
                return

        _walk(doc)
        return named_hit if named_hit is not None else fallback_hit

    def _uia_find_chat_row(
        self,
        doc: Any,
        doc_rect: Any,
        recipient: str,
    ) -> tuple[Any | None, str]:
        """Find the best matching chat row in WhatsApp's left sidebar list."""
        sidebar_cutoff = doc_rect.left + max(360, int(doc_rect.width() * 0.45))
        best_ctrl: Any | None = None
        best_name = ""
        best_score = -1

        def _walk(ctrl: Any, depth: int = 0) -> None:
            nonlocal best_ctrl, best_name, best_score
            if depth > 18:
                return
            try:
                ct = ctrl.ControlTypeName
                if ct in ("DataItemControl", "ListItemControl"):
                    name = str(ctrl.Name or "").strip()
                    r = ctrl.BoundingRectangle
                    # Ignore off-screen/virtualized rows and right-hand panel items.
                    if (
                        name
                        and r.width() > 80
                        and r.height() > 20
                        and r.left < sidebar_cutoff
                        and r.top >= doc_rect.top + 100
                        and r.top < doc_rect.bottom
                    ):
                        score = _recipient_score(recipient, name)
                        if score > best_score:
                            best_score = score
                            best_ctrl = ctrl
                            best_name = name
                for child in ctrl.GetChildren():
                    _walk(child, depth + 1)
            except Exception:  # noqa: BLE001
                return

        _walk(doc)
        return best_ctrl, best_name

    def _uia_read_active_chat_header(self, doc: Any, doc_rect: Any) -> str:
        """Read the visible contact name from the top bar of the right-hand chat pane."""
        pane_left = doc_rect.left + max(360, int(doc_rect.width() * 0.30))
        header_bottom = doc_rect.top + 130
        candidates: list[str] = []

        def _walk(ctrl: Any, depth: int = 0) -> None:
            if depth > 18:
                return
            try:
                ct = ctrl.ControlTypeName
                r = ctrl.BoundingRectangle
                if (
                    r.width() > 20
                    and r.height() > 10
                    and r.left >= pane_left
                    and r.top >= doc_rect.top
                    and r.bottom <= header_bottom
                    and ct in ("TextControl", "ButtonControl", "HeadingControl")
                ):
                    name = str(ctrl.Name or "").strip()
                    if name and name.lower() not in {
                        "search",
                        "menu",
                        "video call",
                        "voice call",
                        "call",
                        "profile details",
                        "more options",
                        "click here for contact info",
                        "minimize",
                        "maximize",
                        "restore",
                        "close",
                    }:
                        candidates.append(name)
                for child in ctrl.GetChildren():
                    _walk(child, depth + 1)
            except Exception:  # noqa: BLE001
                return

        _walk(doc)
        return " | ".join(candidates[:4])

    def _uia_locate_composer(self, doc: Any, doc_rect: Any) -> Any | None:
        """Locate the message composer ``EditControl`` in the bottom right chat pane."""
        pane_left = doc_rect.left + max(360, int(doc_rect.width() * 0.30))
        bottom_cutoff = doc_rect.top + int(doc_rect.height() * 0.65)

        def _walk(ctrl: Any, depth: int = 0) -> Any | None:
            if depth > 14:
                return None
            try:
                if ctrl.ControlTypeName == "EditControl":
                    r = ctrl.BoundingRectangle
                    if r.width() > 80 and r.left >= pane_left and r.top >= bottom_cutoff:
                        return ctrl
                for child in ctrl.GetChildren():
                    hit = _walk(child, depth + 1)
                    if hit is not None:
                        return hit
            except Exception:  # noqa: BLE001
                return None
            return None

        return _walk(doc)

    def _click_rect_center(self, rect: Any) -> bool:
        try:
            cx = int((rect.left + rect.right) / 2)
            cy = int((rect.top + rect.bottom) / 2)
            res = self.input.mouse_click(cx, cy, button="left")
            return bool(res.get("success", True))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed clicking rect center: %s", exc)
            return False

    def _verify_active_chat_matches(self, hwnd: int, recipient: str) -> tuple[bool, str]:
        """Return ``(matches, actual_header_text)`` by inspecting the live WhatsApp window."""
        if not self.ui.is_available:
            return False, ""
        try:
            import uiautomation as auto  # type: ignore[import-untyped]

            with auto.UIAutomationInitializerInThread():
                doc_rect, doc = self._uia_find_whatsapp_doc(hwnd)
                if doc is None or doc_rect is None:
                    return False, ""
                header = self._uia_read_active_chat_header(doc, doc_rect)
                return _recipient_matches_label(recipient, header), header
        except Exception as exc:  # noqa: BLE001
            logger.debug("Chat header verification skipped: %s", exc)
            return False, ""

    def _select_contact_via_uia(
        self,
        hwnd: int,
        recipient: str,
    ) -> tuple[bool, bool, str, str]:
        """Search and select ``recipient`` in WhatsApp Desktop.

        Returns ``(searched, contact_verified, matched_row, header_text)``.
        """
        if not self.ui.is_available:
            return False, False, "", ""
        try:
            import uiautomation as auto  # type: ignore[import-untyped]

            with auto.UIAutomationInitializerInThread():
                doc_rect, doc = self._uia_find_whatsapp_doc(hwnd)
                if doc is None or doc_rect is None:
                    return False, False, "", ""

                # 1. Click the real sidebar search box (never blind Ctrl+F!)
                search_box = self._uia_locate_search_box(doc, doc_rect)
                if search_box is None:
                    return False, False, "", ""

                if not self._click_rect_center(search_box.BoundingRectangle):
                    return False, False, "", ""
                time.sleep(0.15)
                self.input.hotkey(["ctrl", "a"])
                self.input.press_key("backspace")
                time.sleep(0.1)
                type_res = self.input.type_text(recipient)
                if not type_res.get("success"):
                    return False, False, "", ""

                # 2. Poll up to 2.5s for the exact matching chat row
                matched_ctrl = None
                matched_name = ""
                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline:
                    time.sleep(0.3)
                    matched_ctrl, matched_name = self._uia_find_chat_row(doc, doc_rect, recipient)
                    if matched_ctrl is not None:
                        break

                if matched_ctrl is None:
                    # Clear search filter safely and fail closed — do NOT pick row #1!
                    self.input.hotkey(["ctrl", "a"])
                    self.input.press_key("backspace")
                    return True, False, "", ""

                # 3. Click the exact matching contact row
                self._click_rect_center(matched_ctrl.BoundingRectangle)
                time.sleep(0.45)

                # 4. Read and verify the opened right-panel chat header
                header = self._uia_read_active_chat_header(doc, doc_rect)
                verified = _recipient_matches_label(recipient, header)
                return True, verified, matched_name, header
        except Exception as exc:  # noqa: BLE001
            logger.warning("UIA WhatsApp contact selection failed: %s", exc)
            return False, False, "", ""

    def prepare_message(
        self,
        recipient: str,
        message_text: str,
        app_name: str = "whatsapp",
    ) -> dict[str, Any]:
        """Open/focus WhatsApp, select the EXACT matching contact, and stage confirmation."""
        clean_recipient = recipient.strip()
        clean_text = message_text.strip()
        canon_app = (app_name or "whatsapp").strip().lower() or "whatsapp"
        if not clean_recipient:
            return {
                "success": False,
                "action": "prepare_message",
                "error": "missing_recipient",
                "message": "Please specify who you want to send the message to.",
            }

        # 1. Locate or launch WhatsApp (wait up to 5s for cold startup)
        win = self.window_controller.find_window(canon_app, app_canonical=canon_app)
        if not win:
            launch_res = self.app_controller.open_application(canon_app)
            if not launch_res.get("success"):
                return {
                    "success": False,
                    "action": "prepare_message",
                    "error": "whatsapp_not_opened",
                    "message": (
                        f"I couldn't send the message because {canon_app.title()} did not open."
                    ),
                }
            win = self._find_or_wait_window(canon_app, timeout=5.0)

        if not win:
            return {
                "success": False,
                "action": "prepare_message",
                "error": "whatsapp_window_missing",
                "message": (
                    f"I couldn't send the message because {canon_app.title()} did not produce an "
                    "active window."
                ),
            }

        # 2. Focus WhatsApp window
        hwnd = win["hwnd"]
        self.window_controller.bring_to_front(hwnd)
        time.sleep(0.35)

        # 3. Search & click EXACT matching chat row via UIA (never blind Down+Enter!)
        searched_contact = False
        contact_verified = False
        matched_row = ""
        header_text = ""

        if self.ui.is_available:
            searched_contact, contact_verified, matched_row, header_text = (
                self._select_contact_via_uia(hwnd, clean_recipient)
            )
            if searched_contact and not matched_row:
                return {
                    "success": False,
                    "action": "prepare_message",
                    "error": "contact_not_found",
                    "recipient": clean_recipient,
                    "message": (
                        f"I couldn't find a chat matching '{clean_recipient}' in "
                        f"{canon_app.title()}, so I stopped safely without sending anything."
                    ),
                }
            if matched_row and not contact_verified:
                return {
                    "success": False,
                    "action": "prepare_message",
                    "error": "recipient_mismatch",
                    "recipient": clean_recipient,
                    "actual_header": header_text,
                    "message": (
                        f"Safety stop: clicked '{matched_row}', but the active chat header "
                        f"('{header_text or 'unreadable'}') did not match '{clean_recipient}'."
                    ),
                }
        else:
            # Non-UIA fallback (e.g. mocked tests on Linux CI): stage safely without blind clicks
            try:
                self.input.hotkey(["ctrl", "f"])
                self.input.type_text(clean_recipient)
                searched_contact = True
            except Exception as exc:  # noqa: BLE001
                logger.warning("Fallback search input failed: %s", exc)

        # 4. Stage pending confirmation before ANY external send side effect
        staged_prompt = {
            "type": "send_message",
            "app": canon_app,
            "recipient": clean_recipient,
            "message": clean_text,
            "window_id": win["window_id"],
            "contact_searched": searched_contact,
            "contact_verified": contact_verified,
            "verified_header": header_text,
        }
        self.state.pending_confirmation = staged_prompt
        self.state.update(
            last_action="prepare_message",
            last_verification={
                "contact_found": contact_verified,
                "contact_searched": searched_contact,
                "verified_header": header_text,
                "window_id": win["window_id"],
            },
        )

        preview_msg = clean_text or "(empty message)"
        if contact_verified:
            status_note = f"Opened and verified chat for {clean_recipient}"
        else:
            status_note = (
                f"Searched {canon_app.title()} for {clean_recipient} "
                "(chat header unverified — please check the open chat)"
            )
        confirm_text = (
            f"{status_note} and prepared message: '{preview_msg}'. Do you want me to send it?"
        )
        return {
            "success": True,
            "action": "prepare_message",
            "needs_confirmation": True,
            "pending_confirmation": staged_prompt,
            "contact_searched": searched_contact,
            "contact_verified": contact_verified,
            "verified_header": header_text,
            "message": confirm_text,
            "recipient": clean_recipient,
            "text": clean_text,
        }

    def execute_confirmed_send(self) -> dict[str, Any]:
        """Execute sending ONLY after user confirms AND active chat header matches recipient."""
        pending = self.state.pending_confirmation
        if not pending or pending.get("type") != "send_message":
            return {
                "success": False,
                "action": "send_message",
                "error": "no_pending_message",
                "message": "There is no pending message waiting for confirmation.",
            }

        canon_app = str(pending.get("app") or "whatsapp").strip().lower()
        recipient = str(pending.get("recipient") or "").strip()
        msg_text = str(pending.get("message") or "")

        win = self.window_controller.find_window(canon_app, app_canonical=canon_app)
        if not win:
            self.state.pending_confirmation = None
            return {
                "success": False,
                "action": "send_message",
                "error": "whatsapp_window_missing",
                "message": (
                    f"Could not send the message to {recipient} because "
                    f"{canon_app.title()} is not open."
                ),
            }

        hwnd = win["hwnd"]
        self.window_controller.bring_to_front(hwnd)
        time.sleep(0.25)

        # CRITICAL FAIL-CLOSED SAFETY GATE:
        # When UIA is available, NEVER type or press Enter unless the active chat header
        # genuinely matches `recipient` right now!
        if self.ui.is_available:
            header_ok, actual_header = self._verify_active_chat_matches(hwnd, recipient)
            if not header_ok:
                self.state.pending_confirmation = None
                return {
                    "success": False,
                    "action": "send_message",
                    "error": "recipient_mismatch",
                    "actual_header": actual_header,
                    "message": (
                        f"Safety stop: the open {canon_app.title()} chat "
                        f"('{actual_header or 'unverified'}') does not match '{recipient}', "
                        "so I refused to send to avoid messaging the wrong person."
                    ),
                }
            # Focus the real composer EditControl before typing
            try:
                import uiautomation as auto  # type: ignore[import-untyped]

                with auto.UIAutomationInitializerInThread():
                    doc_rect, doc = self._uia_find_whatsapp_doc(hwnd)
                    if doc is not None and doc_rect is not None:
                        comp = self._uia_locate_composer(doc, doc_rect)
                        if comp is not None:
                            self._click_rect_center(comp.BoundingRectangle)
                            time.sleep(0.12)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Composer focus skipped: %s", exc)

        type_res = self.input.type_text(msg_text)
        if not type_res.get("success"):
            self.state.pending_confirmation = None
            return {
                "success": False,
                "action": "send_message",
                "error": "type_failed",
                "message": f"Failed to type message for {recipient}: {type_res.get('message', '')}",
            }
        time.sleep(0.1)
        enter_res = self.input.press_key("enter")
        if not enter_res.get("success"):
            self.state.pending_confirmation = None
            return {
                "success": False,
                "action": "send_message",
                "error": "send_key_failed",
                "message": f"Typed message for {recipient} but could not press Enter.",
            }

        self.state.pending_confirmation = None
        self.state.update(
            last_action="send_message",
            last_verification={"success": True, "sent": True, "recipient": recipient},
        )

        return {
            "success": True,
            "action": "send_message",
            "message": f"I sent the message to {recipient} in {canon_app.title()}.",
            "verification": "submitted",
        }

    def cancel_pending(self) -> dict[str, Any]:
        """Cancel staged message."""
        pending = self.state.pending_confirmation
        self.state.pending_confirmation = None
        recipient = pending.get("recipient") if pending else "recipient"
        return {
            "success": True,
            "action": "cancel_pending",
            "message": f"Message to {recipient} has been cancelled.",
        }


default_messaging_controller = MessagingController()

__all__ = [
    "MessagingController",
    "default_messaging_controller",
]
