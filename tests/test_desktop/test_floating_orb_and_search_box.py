"""Tests for WhatsApp unnamed search box fallback and floating orb helpers."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from app.desktop.messaging_controller import MessagingController


def _rect(left: int, top: int, right: int, bottom: int) -> SimpleNamespace:
    return SimpleNamespace(
        left=left,
        top=top,
        right=right,
        bottom=bottom,
        width=lambda: right - left,
        height=lambda: bottom - top,
    )


def test_uia_locate_search_box_falls_back_to_unnamed_sidebar_edit() -> None:
    """When WhatsApp search box has text in it, Name becomes '' — must still match!"""
    unnamed_search = SimpleNamespace(
        ControlTypeName="EditControl",
        Name="",
        BoundingRectangle=_rect(133, 114, 372, 135),
        GetChildren=lambda: [],
    )
    doc = SimpleNamespace(
        ControlTypeName="DocumentControl",
        Name="WhatsApp",
        BoundingRectangle=_rect(0, 0, 1920, 1032),
        GetChildren=lambda: [unnamed_search],
    )
    mc = MessagingController(
        app_controller=MagicMock(),
        window_controller=MagicMock(),
        ui_automation=MagicMock(),
        input_controller=MagicMock(),
    )
    found = mc._uia_locate_search_box(doc, doc.BoundingRectangle)
    assert found is unnamed_search


def test_floating_orb_module_imports_cleanly_and_defines_states() -> None:
    from app.desktop import floating_orb

    assert floating_orb.DEFAULT_WS_URL.startswith("ws://127.0.0.1:8000")
    for state in ("ready", "working", "approval", "verified", "error"):
        assert state in floating_orb._STATE_COLORS
