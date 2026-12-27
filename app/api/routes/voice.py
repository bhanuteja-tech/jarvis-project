"""ElevenLabs Text-to-Speech API route for high-fidelity voice playback."""

from __future__ import annotations

import logging
import re
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, File, HTTPException, Request, Response, UploadFile

from app.config.settings import get_settings

logger = logging.getLogger(__name__)

router = APIRouter(tags=["voice"])

DEFAULT_VOICE_ID = "21m00Tcm4TlvDq8ikWAM"  # Rachel (default ElevenLabs female voice)
_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9]{10,64}$")
_MAX_STT_BYTES = 10 * 1024 * 1024  # 10 MB cap
_ALLOWED_AUDIO_TYPES = {
    "audio/webm",
    "audio/ogg",
    "audio/wav",
    "audio/x-wav",
    "audio/mp4",
    "audio/mpeg",
    "audio/m4a",
    "audio/x-m4a",
    "video/webm",
}


def _elevenlabs_key(request: Request) -> str:
    settings = getattr(request.app.state, "settings", None) or get_settings()
    return (
        settings.elevenlabs_api_key.get_secret_value().strip()
        or settings.eleven_labs_api_key.get_secret_value().strip()
    )


def _clean_text_for_tts(text: str) -> str:
    """Remove markdown artifacts and code snippets before sending to ElevenLabs."""
    if not text:
        return ""
    clean = re.sub(r"```[\s\S]*?```", "", text)
    clean = re.sub(r"`([^`]+)`", r"\1", clean)
    clean = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", clean)
    clean = re.sub(r"[#*_\-]", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:1000]  # Cap at 1000 chars per TTS chunk for latency & quota


@router.get("/api/voice/capabilities")
async def voice_capabilities(request: Request) -> dict[str, Any]:
    """Safe metadata telling the frontend which STT mode is active (never leaks keys)."""
    has_key = bool(_elevenlabs_key(request))
    return {
        "stt_available": has_key,
        "stt_provider": "elevenlabs_scribe" if has_key else "browser",
    }


@router.post("/api/voice/stt")
async def speech_to_text(
    request: Request,
    file: Annotated[UploadFile, File(...)],
) -> dict[str, Any]:
    """Transcribe a short audio clip via ElevenLabs Scribe v2."""
    api_key = _elevenlabs_key(request)
    if not api_key:
        raise HTTPException(
            status_code=503,
            detail={"code": "no_voice_key", "message": "ElevenLabs API key is not configured"},
        )

    raw_ct = (file.content_type or "audio/webm").split(";")[0].strip().lower()
    if raw_ct not in _ALLOWED_AUDIO_TYPES:
        raw_ct = "audio/webm"

    audio_bytes = await file.read(_MAX_STT_BYTES + 1)
    if not audio_bytes:
        raise HTTPException(
            status_code=400,
            detail={"code": "empty_audio", "message": "Audio upload was empty"},
        )
    if len(audio_bytes) > _MAX_STT_BYTES:
        raise HTTPException(
            status_code=413,
            detail={"code": "audio_too_large", "message": "Audio upload exceeds 10 MB limit"},
        )

    filename = (file.filename or "utterance.webm").strip() or "utterance.webm"
    transport = getattr(request.app.state, "voice_http_transport", None)
    try:
        async with httpx.AsyncClient(timeout=20.0, transport=transport) as client:
            resp = await client.post(
                "https://api.elevenlabs.io/v1/speech-to-text",
                headers={"xi-api-key": api_key},
                files={"file": (filename, audio_bytes, raw_ct)},
                data={"model_id": "scribe_v2"},
            )
    except httpx.HTTPError as exc:
        logger.warning("Failed to connect to ElevenLabs STT: %s", type(exc).__name__)
        raise HTTPException(
            status_code=502,
            detail={
                "code": "elevenlabs_stt_connection_error",
                "message": "Could not reach speech-to-text provider",
            },
        ) from exc

    if resp.status_code != 200:
        logger.warning("ElevenLabs STT error status_code=%s", resp.status_code)
        raise HTTPException(
            status_code=502 if resp.status_code >= 500 else resp.status_code,
            detail={
                "code": "elevenlabs_stt_error",
                "message": "Speech-to-text provider returned an error",
            },
        )

    data = resp.json()
    transcript = str(data.get("text") or "").strip()
    dur = float(data.get("audio_duration_secs") or 0.0)
    logger.info(
        "Voice STT ok bytes=%d chars=%d dur=%.2fs",
        len(audio_bytes),
        len(transcript),
        dur,
    )
    return {
        "text": transcript,
        "language_code": str(data.get("language_code") or "en"),
        "audio_duration_secs": dur,
        "provider": "elevenlabs_scribe",
    }


@router.post("/api/voice/tts")
async def text_to_speech(request: Request) -> Response:
    """Stream MP3 audio synthesized via ElevenLabs API."""
    api_key = _elevenlabs_key(request)
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail={"code": "no_voice_key", "message": "ElevenLabs API key is not configured"},
        )

    try:
        payload: dict[str, Any] = await request.json()
    except Exception:
        payload = {}

    raw_text = str(payload.get("text") or "").strip()
    clean_text = _clean_text_for_tts(raw_text)
    if not clean_text:
        raise HTTPException(
            status_code=400,
            detail={"code": "empty_text", "message": "No speakable text provided"},
        )

    voice_id = str(payload.get("voice_id") or DEFAULT_VOICE_ID).strip()
    if not _VOICE_ID_RE.fullmatch(voice_id):
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_voice_id", "message": "Invalid voice_id format"},
        )
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"

    headers = {
        "xi-api-key": api_key,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    body = {
        "text": clean_text,
        "model_id": "eleven_monolingual_v1",
        "voice_settings": {
            "stability": 0.5,
            "similarity_boost": 0.75,
        },
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, headers=headers, json=body)
            if resp.status_code != 200:
                logger.warning(
                    "ElevenLabs API error status_code=%s",
                    resp.status_code,
                )
                raise HTTPException(
                    status_code=502 if resp.status_code >= 500 else resp.status_code,
                    detail={
                        "code": "elevenlabs_error",
                        "message": "Voice synthesis provider returned an error",
                    },
                )
            return Response(content=resp.content, media_type="audio/mpeg")
    except httpx.HTTPError as exc:
        logger.exception("Failed to connect to ElevenLabs API")
        raise HTTPException(
            status_code=502,
            detail={
                "code": "elevenlabs_connection_error",
                "message": "Could not reach voice synthesis provider",
            },
        ) from exc
