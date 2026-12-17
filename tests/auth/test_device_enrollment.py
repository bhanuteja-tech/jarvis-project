"""Tests for enrolled local-agent device credentials."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4
from unittest.mock import MagicMock

from app.api.routes.devices import _token_hash, verify_device_credential


def test_device_credential_is_hashed_deterministically() -> None:
    assert _token_hash("secret") == _token_hash("secret")
    assert _token_hash("secret") != _token_hash("other")
    assert len(_token_hash("secret")) == 64


def test_verify_device_credential_requires_matching_owner_and_secret() -> None:
    device_id = uuid4()
    device = MagicMock()
    device.id = device_id
    device.token_hash = _token_hash("device-secret")
    db = MagicMock()
    db.scalar.return_value = device

    result = verify_device_credential(
        db,
        user_id="owner-1",
        device_id=str(device_id),
        credential="device-secret",
    )

    assert result is device
    assert device.last_seen_at.tzinfo is not None
    db.commit.assert_called_once()


def test_invalid_device_id_is_rejected_without_database_lookup() -> None:
    db = MagicMock()

    result = verify_device_credential(
        db,
        user_id="owner-1",
        device_id="not-a-uuid",
        credential="device-secret",
    )

    assert result is None
    db.scalar.assert_not_called()
    db.commit.assert_not_called()


def test_wrong_device_secret_is_rejected() -> None:
    device = MagicMock()
    device.token_hash = _token_hash("correct-secret")
    db = MagicMock()
    db.scalar.return_value = device

    result = verify_device_credential(
        db,
        user_id="owner-1",
        device_id=str(uuid4()),
        credential="wrong-secret",
    )

    assert result is None
    db.commit.assert_not_called()
