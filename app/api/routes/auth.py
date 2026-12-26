"""Authentication REST API routes: register, login, refresh, logout, profile, GDPR."""

from __future__ import annotations

import logging
import time
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DBSession

from app.auth.dependencies import get_current_user
from app.auth.revocation import revocation_store
from app.auth.schemas import Token, TokenPayload, UserCreate, UserLogin, UserResponse
from app.auth.security import (
    ExpiredTokenError,
    InvalidTokenError,
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    verify_password,
)
from app.config.settings import Settings, get_settings
from app.db.models import (
    PipelineRunORM,
    ResumeArtifactORM,
    SavedJobORM,
    UserLlmPreferenceORM,
    UserORM,
)
from app.db.session import get_db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])

REFRESH_COOKIE_NAME = "jarvis_refresh_token"


def _set_refresh_cookie(response: Response, refresh_token: str, settings: Settings) -> None:
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=refresh_token,
        httponly=True,
        samesite="lax",
        secure=(settings.environment == "production"),
        max_age=settings.jwt_refresh_token_expire_days * 86400,
        path="/api/auth",
    )


def _clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(key=REFRESH_COOKIE_NAME, path="/api/auth")


def _extract_refresh_token(
    request: Request,
    query_token: str | None,
    body: Any,
) -> str | None:
    if isinstance(body, dict) and isinstance(body.get("refresh_token"), str):
        tok = body["refresh_token"].strip()
        if tok:
            return tok
    if query_token and query_token.strip():
        return query_token.strip()
    cookie_tok = request.cookies.get(REFRESH_COOKIE_NAME)
    if cookie_tok and cookie_tok.strip():
        return cookie_tok.strip()
    return None


def _app_settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", None) or get_settings()


@router.post("/register", response_model=Token, status_code=status.HTTP_201_CREATED)
def register_user(
    payload: UserCreate,
    request: Request,
    response: Response,
    db: Annotated[DBSession, Depends(get_db)],
) -> Token:
    """Register a new user account and return JWT credentials."""
    email = payload.email.lower().strip()
    existing = db.scalar(select(UserORM).where(UserORM.email == email))
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A user with this email already exists",
        )

    user = UserORM(
        email=email,
        hashed_password=hash_password(payload.password),
        full_name=payload.full_name,
        is_active=True,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A user with this email already exists",
        ) from exc
    db.refresh(user)

    settings = _app_settings(request)
    access_token = create_access_token(str(user.id), user.email, settings=settings)
    refresh_token = create_refresh_token(str(user.id), user.email, settings=settings)
    _set_refresh_cookie(response, refresh_token, settings)

    return Token(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.jwt_access_token_expire_minutes * 60,
    )


@router.post("/login", response_model=Token)
def login_user(
    payload: UserLogin,
    request: Request,
    response: Response,
    db: Annotated[DBSession, Depends(get_db)],
) -> Token:
    """Authenticate with email and password and return JWT credentials."""
    user = db.scalar(select(UserORM).where(UserORM.email == payload.email.lower().strip()))
    if not user or not verify_password(payload.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is inactive",
        )

    settings = _app_settings(request)
    access_token = create_access_token(str(user.id), user.email, settings=settings)
    refresh_token = create_refresh_token(str(user.id), user.email, settings=settings)
    _set_refresh_cookie(response, refresh_token, settings)

    return Token(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.jwt_access_token_expire_minutes * 60,
    )


@router.post("/refresh", response_model=Token)
async def refresh_token_endpoint(
    request: Request,
    response: Response,
    db: Annotated[DBSession, Depends(get_db)],
    refresh_token: Annotated[str | None, Query()] = None,
) -> Token:
    """Rotate a valid, unrevoked refresh token (JSON body, cookie, or query fallback)."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - empty/non-JSON body handled below
        body = None

    token_value = _extract_refresh_token(request, refresh_token, body)
    if not token_value:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="refresh_token is required",
        )

    settings = _app_settings(request)
    try:
        claims: TokenPayload = decode_token(
            token_value, expected_type="refresh", settings=settings
        )
    except ExpiredTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token has expired",
        ) from exc
    except InvalidTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        ) from exc

    # Fast-reject already-revoked tokens, then atomically claim on rotation.
    if revocation_store.is_revoked(claims.jti, db=db):
        _clear_refresh_cookie(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token has been revoked",
        )

    try:
        user_uuid = uuid.UUID(str(claims.sub))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid user ID in refresh token",
        ) from exc
    user = db.scalar(select(UserORM).where(UserORM.id == user_uuid))
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive",
        )

    # Atomic single-use claim prevents concurrent refresh races across workers.
    ttl = max(1, int((claims.exp or 0) - time.time()))
    if not revocation_store.claim_once(claims.jti, ttl_seconds=ttl, db=db):
        _clear_refresh_cookie(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token has been revoked",
        )

    new_access = create_access_token(str(user.id), user.email, settings=settings)
    new_refresh = create_refresh_token(str(user.id), user.email, settings=settings)
    _set_refresh_cookie(response, new_refresh, settings)

    return Token(
        access_token=new_access,
        refresh_token=new_refresh,
        token_type="bearer",
        expires_in=settings.jwt_access_token_expire_minutes * 60,
    )


@router.post("/logout", status_code=status.HTTP_200_OK)
async def logout_user(
    request: Request,
    response: Response,
    db: Annotated[DBSession, Depends(get_db)],
    refresh_token: Annotated[str | None, Query()] = None,
) -> dict[str, bool]:
    """Revoke the presented refresh token durably and clear the HttpOnly cookie."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None

    token_value = _extract_refresh_token(request, refresh_token, body)
    revoked = False
    if token_value:
        settings = _app_settings(request)
        try:
            claims = decode_token(token_value, expected_type="refresh", settings=settings)
            ttl = max(1, int((claims.exp or 0) - time.time()))
            revocation_store.revoke(claims.jti, ttl_seconds=ttl, db=db)
            revoked = True
        except (ExpiredTokenError, InvalidTokenError):
            pass

    _clear_refresh_cookie(response)
    return {"logged_out": True, "token_revoked": revoked}


@router.get("/me", response_model=UserResponse)
def get_user_profile(
    current_user: Annotated[UserORM, Depends(get_current_user)],
) -> UserResponse:
    """Get authenticated user's profile."""
    return UserResponse.model_validate(current_user)


@router.get("/me/export")
def export_user_data(
    current_user: Annotated[UserORM, Depends(get_current_user)],
    db: Annotated[DBSession, Depends(get_db)],
) -> dict[str, Any]:
    """GDPR-style data export containing the user's non-secret records."""
    saved_jobs = db.scalars(
        select(SavedJobORM).where(SavedJobORM.user_id == current_user.id)
    ).all()
    resumes = db.scalars(
        select(ResumeArtifactORM).where(ResumeArtifactORM.user_id == current_user.id)
    ).all()
    runs = db.scalars(
        select(PipelineRunORM).where(PipelineRunORM.user_id == current_user.id)
    ).all()
    prefs = db.scalar(
        select(UserLlmPreferenceORM).where(UserLlmPreferenceORM.user_id == current_user.id)
    )
    return {
        "user": UserResponse.model_validate(current_user).model_dump(mode="json"),
        "saved_jobs": [
            {
                "job_key": j.job_key,
                "title": j.title,
                "company": j.company,
                "location": j.location,
                "job_url": j.job_url,
                "source": j.source,
                "status": j.status,
            }
            for j in saved_jobs
        ],
        "resumes": [
            {
                "id": str(r.id),
                "filename": r.filename,
                "content_sha256": r.content_sha256,
                "is_active": r.is_active,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in resumes
        ],
        "pipeline_runs": [
            {
                "run_id": r.run_id,
                "jobs_count": r.jobs_count,
                "matches_count": r.matches_count,
                "validation_status": r.validation_status,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in runs
        ],
        "llm_preferences": (
            {
                "routing_enabled": prefs.routing_enabled,
                "preferred_provider": prefs.preferred_provider,
                "fallback_providers": list(prefs.fallback_providers or []),
            }
            if prefs
            else None
        ),
    }


@router.delete("/me", status_code=status.HTTP_200_OK)
def delete_user_account(
    response: Response,
    current_user: Annotated[UserORM, Depends(get_current_user)],
    db: Annotated[DBSession, Depends(get_db)],
) -> dict[str, bool]:
    """Delete the authenticated user and cascade-delete all owned records."""
    db.delete(current_user)
    db.commit()
    _clear_refresh_cookie(response)
    return {"deleted": True}
