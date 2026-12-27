"""Tests for enrolled local-agent device credentials and multi-tenant isolation."""

from __future__ import annotations

from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.routes.devices import (
    DeviceEnrollRequest,
    _token_hash,
    enroll_device,
    list_devices,
    revoke_device,
    verify_device_credential,
)
from app.db.models import AgentDeviceORM, UserORM


def test_device_credential_is_hashed_deterministically() -> None:
    assert _token_hash("secret") == _token_hash("secret")
    assert _token_hash("secret") != _token_hash("other")
    assert len(_token_hash("secret")) == 64


def test_invalid_device_or_user_id_is_rejected_without_db_lookup() -> None:
    db = MagicMock()
    assert verify_device_credential(db, user_id=uuid4(), device_id="not-a-uuid", credential="s") is None
    assert verify_device_credential(db, user_id="not-a-uuid", device_id=uuid4(), credential="s") is None
    assert verify_device_credential(db, user_id=uuid4(), device_id=uuid4(), credential="") is None
    db.scalar.assert_not_called()
    db.commit.assert_not_called()


def test_device_lifecycle_and_cross_user_isolation() -> None:
    engine = create_engine("sqlite:///:memory:")
    UserORM.__table__.create(engine)
    AgentDeviceORM.__table__.create(engine)
    Session = sessionmaker(bind=engine)

    with Session() as db:
        user_a = UserORM(email="a@example.com", hashed_password="h", full_name="User A")
        user_b = UserORM(email="b@example.com", hashed_password="h", full_name="User B")
        db.add_all([user_a, user_b])
        db.commit()
        db.refresh(user_a)
        db.refresh(user_b)

        # User A enrolls a device; secret revealed once, only hash stored.
        enrolled = enroll_device(DeviceEnrollRequest(name="Home PC"), user_a, db)
        assert enrolled.name == "Home PC"
        assert enrolled.credential
        stored = db.get(AgentDeviceORM, enrolled.id)
        assert stored is not None
        assert stored.token_hash == _token_hash(enrolled.credential)
        assert stored.token_hash != enrolled.credential

        # Listing scopes strictly to owner and omits secret/hash.
        a_list = list_devices(user_a, db)
        assert len(a_list) == 1 and a_list[0].id == enrolled.id and a_list[0].revoked is False
        assert not hasattr(a_list[0], "token_hash")
        assert list_devices(user_b, db) == []

        # Verification succeeds only for matching owner + secret.
        assert verify_device_credential(db, user_id=user_b.id, device_id=enrolled.id, credential=enrolled.credential) is None
        assert verify_device_credential(db, user_id=user_a.id, device_id=enrolled.id, credential="wrong") is None
        ok = verify_device_credential(db, user_id=user_a.id, device_id=enrolled.id, credential=enrolled.credential)
        assert ok is not None and ok.id == enrolled.id and ok.last_seen_at is not None

        # User B cannot revoke User A's device (404).
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            revoke_device(enrolled.id, user_b, db)
        assert exc.value.status_code == 404

        # User A revokes device; subsequent verification fails closed.
        revoke_device(enrolled.id, user_a, db)
        assert verify_device_credential(db, user_id=user_a.id, device_id=enrolled.id, credential=enrolled.credential) is None
        assert list_devices(user_a, db)[0].revoked is True
