"""Enrollment and revocation endpoints for local desktop agents."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session as DBSession

from app.auth.dependencies import get_current_user
from app.db.models import AgentDeviceORM, UserORM
from app.db.session import get_db

router = APIRouter(prefix="/api/devices", tags=["devices"])


class DeviceEnrollRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class DeviceEnrollResponse(BaseModel):
    id: UUID
    name: str
    credential: str
    warning: str = "Copy this credential now. It will not be shown again."


class DeviceSummary(BaseModel):
    id: UUID
    name: str
    created_at: datetime
    last_seen_at: datetime | None
    revoked: bool


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@router.post("", response_model=DeviceEnrollResponse, status_code=status.HTTP_201_CREATED)
def enroll_device(
    payload: DeviceEnrollRequest,
    current_user: Annotated[UserORM, Depends(get_current_user)],
    db: Annotated[DBSession, Depends(get_db)],
) -> DeviceEnrollResponse:
    """Enroll a local agent for the authenticated user; reveal secret only once."""
    clean_name = payload.name.strip()
    if not clean_name:
        raise HTTPException(status_code=422, detail="Device name cannot be blank")
    credential = secrets.token_urlsafe(32)
    device = AgentDeviceORM(
        user_id=current_user.id,
        name=clean_name,
        token_hash=_token_hash(credential),
    )
    db.add(device)
    db.commit()
    db.refresh(device)
    return DeviceEnrollResponse(id=device.id, name=device.name, credential=credential)


@router.get("", response_model=list[DeviceSummary])
def list_devices(
    current_user: Annotated[UserORM, Depends(get_current_user)],
    db: Annotated[DBSession, Depends(get_db)],
) -> list[DeviceSummary]:
    devices = db.scalars(
        select(AgentDeviceORM)
        .where(AgentDeviceORM.user_id == current_user.id)
        .order_by(AgentDeviceORM.created_at.desc())
    ).all()
    return [
        DeviceSummary(
            id=device.id,
            name=device.name,
            created_at=device.created_at,
            last_seen_at=device.last_seen_at,
            revoked=device.revoked_at is not None,
        )
        for device in devices
    ]


@router.delete("/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_device(
    device_id: UUID,
    current_user: Annotated[UserORM, Depends(get_current_user)],
    db: Annotated[DBSession, Depends(get_db)],
) -> None:
    device = db.scalar(
        select(AgentDeviceORM).where(
            AgentDeviceORM.id == device_id,
            AgentDeviceORM.user_id == current_user.id,
        )
    )
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found")
    if device.revoked_at is None:
        device.revoked_at = datetime.now(UTC)
        db.add(device)
        db.commit()


def verify_device_credential(
    db: DBSession, *, user_id: str | UUID, device_id: str | UUID, credential: str
) -> AgentDeviceORM | None:
    """Verify a device secret without accepting a client-supplied ID as identity."""
    try:
        parsed_device_id = device_id if isinstance(device_id, UUID) else UUID(str(device_id))
        parsed_user_id = user_id if isinstance(user_id, UUID) else UUID(str(user_id))
    except (TypeError, ValueError):
        return None
    if not credential:
        return None
    device = db.scalar(
        select(AgentDeviceORM).where(
            AgentDeviceORM.id == parsed_device_id,
            AgentDeviceORM.user_id == parsed_user_id,
            AgentDeviceORM.revoked_at.is_(None),
        )
    )
    if device is None:
        return None
    candidate_hash = _token_hash(credential)
    if not hmac.compare_digest(device.token_hash, candidate_hash):
        return None
    device.last_seen_at = datetime.now(UTC)
    db.add(device)
    db.commit()
    return device
