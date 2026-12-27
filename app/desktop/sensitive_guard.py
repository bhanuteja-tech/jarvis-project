"""Sensitive-Window & Privacy Guard for visual screen capture.

Suppresses screenshot capture and pauses cloud upload whenever the active window,
URL, or accessibility focus appears to expose passwords, banking, UAC/admin
prompts, or secret credentials.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_SENSITIVE_WINDOW_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"(?i)\b(?:1password|bitwarden|vaultwarden|keepass(?:xc)?|lastpass|dashlane|nordpass|keeper|proton\s*pass|enpass)\b", "password_manager"),
    (r"(?i)\b(?:windows\s+security|user\s+account\s+control|credential\s+manager)\b", "os_security_prompt"),
    (r"(?i)\b(?:incognito|inprivate)\b", "private_browser_window"),
    (r"(?i)\b(?:sign\s+in|log\s*in|2fa|two[- ]factor|authenticator|otp)\b", "auth_screen"),
    (r"(?i)\b(?:checkout|payment|billing|credit\s*card|bank\s+of|chase|wells\s+fargo|paypal|stripe\s+dashboard)\b", "financial_screen"),
)

_SENSITIVE_URL_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"(?i)(?:login|signin|oauth|sso|2fa|mfa|checkout|billing|payment)", "sensitive_url"),
    (r"(?i)(?:1password|bitwarden|lastpass|keepass)", "password_manager_url"),
    (r"(?i)(?:bank|paypal\.com|venmo\.com|chase\.com|wellsfargo\.com|hdfcbank|icicibank|sbi\.co\.in)", "financial_url"),
)

# Normalized privacy modes for visual frame routing.
PRIVACY_MODES = ("local_only", "hybrid", "cloud_fast")


@dataclass(frozen=True)
class SensitiveScreenResult:
    """Outcome of inspecting whether the current screen is safe to capture/send."""

    blocked: bool
    reason: str | None = None
    category: str | None = None
    matched_text: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "blocked": self.blocked,
            "reason": self.reason,
            "category": self.category,
        }


def check_sensitive_screen(
    *,
    window_title: str | None = None,
    url: str | None = None,
    focused_is_password: bool = False,
    custom_blocklist: tuple[str, ...] = (),
) -> SensitiveScreenResult:
    """Fail-closed check before capturing or uploading any screenshot frame."""
    if focused_is_password:
        return SensitiveScreenResult(
            blocked=True,
            reason="Paused visual capture because a password field is focused.",
            category="password_field_focused",
        )

    title = (window_title or "").strip()
    if title:
        title_low = title.lower()
        for custom in custom_blocklist:
            token = custom.strip().lower()
            if token and token in title_low:
                return SensitiveScreenResult(
                    blocked=True,
                    reason=f"Paused visual capture due to user blocklist rule '{token}'.",
                    category="custom_blocklist",
                    matched_text=token,
                )
        for pattern, category in _SENSITIVE_WINDOW_PATTERNS:
            m = re.search(pattern, title)
            if m:
                return SensitiveScreenResult(
                    blocked=True,
                    reason=f"Paused visual capture for sensitive window ({category}).",
                    category=category,
                    matched_text=m.group(0),
                )

    raw_url = (url or "").strip()
    if raw_url:
        for pattern, category in _SENSITIVE_URL_PATTERNS:
            m = re.search(pattern, raw_url)
            if m:
                return SensitiveScreenResult(
                    blocked=True,
                    reason=f"Paused visual capture for sensitive page ({category}).",
                    category=category,
                    matched_text=m.group(0),
                )

    return SensitiveScreenResult(blocked=False)


def cloud_upload_allowed(
    privacy_mode: str,
    *,
    screen_check: SensitiveScreenResult,
) -> tuple[bool, str | None]:
    """Return whether a captured frame may be sent to a cloud VLM."""
    mode = str(privacy_mode or "hybrid").strip().lower()
    if mode == "local_only":
        return False, "privacy_mode='local_only' forbids sending screenshots to cloud providers."
    if screen_check.blocked:
        return False, screen_check.reason or "Sensitive screen detected."
    return True, None


__all__ = [
    "PRIVACY_MODES",
    "SensitiveScreenResult",
    "check_sensitive_screen",
    "cloud_upload_allowed",
]
