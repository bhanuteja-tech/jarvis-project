"""ElevenLabs Text-to-Speech API route for high-fidelity voice playback."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, File, HTTPException, Request, Response, UploadFile

from app.config.settings import Settings, get_settings
from app.voice.stt import LocalSttError, LocalWhisperSttEngine, default_whisper_engine
from app.voice.tts import KokoroTtsEngine, KokoroTtsError, clean_text_for_tts, default_kokoro_engine

logger = logging.getLogger(__name__)

router = APIRouter(tags=["voice"])

DEFAULT_VOICE_ID = "21m00Tcm4TlvDq8ikWAM"  # Rachel (default ElevenLabs female voice)
_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9]{10,64}$")

# Lightweight zero-PII activity beacon so the always-on-top Floating Desktop Orb
# wakes back up automatically whenever the user speaks or starts a task in any tab.
_activity_state: dict[str, Any] = {"seq": 0, "state": "idle", "updated_at": 0.0}


def record_activity(state: str = "working") -> None:
    """Record a non-PII voice/task activity pulse for the Floating Desktop Orb."""
    _activity_state["seq"] = int(_activity_state["seq"]) + 1
    _activity_state["state"] = state
    _activity_state["updated_at"] = time.time()


@router.get("/api/voice/activity")
async def voice_activity() -> dict[str, Any]:
    """Return latest zero-PII activity sequence so the floating orb wakes on use."""
    return dict(_activity_state)
_VALID_TTS_PROVIDERS = {"kokoro", "browser", "elevenlabs"}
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


def _get_settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", None) or get_settings()


def _get_kokoro_engine(request: Request) -> KokoroTtsEngine:
    return getattr(request.app.state, "kokoro_engine", None) or default_kokoro_engine


def _get_whisper_engine(request: Request) -> LocalWhisperSttEngine:
    return getattr(request.app.state, "whisper_engine", None) or default_whisper_engine


def _elevenlabs_key(request: Request) -> str:
    settings = _get_settings(request)
    return (
        settings.elevenlabs_api_key.get_secret_value().strip()
        or settings.eleven_labs_api_key.get_secret_value().strip()
    )


def _clean_text_for_tts(text: str) -> str:
    """Backward-compatible helper delegating to ``app.voice.tts.clean_text_for_tts``."""
    return clean_text_for_tts(text, max_chars=4000)


@router.get("/api/voice/capabilities")
async def voice_capabilities(request: Request) -> dict[str, Any]:
    """Safe metadata telling the frontend which STT/TTS providers are configured."""
    settings = _get_settings(request)
    has_key = bool(_elevenlabs_key(request))
    kokoro_status = _get_kokoro_engine(request).status(settings)
    whisper_status = _get_whisper_engine(request).status(settings)
    whisper_ready = bool(whisper_status.get("available"))
    el_stt_ready = bool(has_key and settings.elevenlabs_stt_fallback_enabled)
    if settings.stt_provider == "elevenlabs" and has_key:
        active_stt = "elevenlabs_scribe"
    elif settings.stt_provider == "faster_whisper" and whisper_ready:
        active_stt = "faster_whisper"
    elif el_stt_ready:
        active_stt = "elevenlabs_scribe"
    else:
        active_stt = "browser"
    return {
        "stt_available": active_stt != "browser",
        "stt_provider": active_stt,
        "whisper_available": whisper_ready,
        "whisper_model": settings.whisper_model,
        "elevenlabs_stt_available": el_stt_ready,
        "tts_provider": settings.tts_provider,
        "tts_fallback_enabled": bool(settings.tts_fallback_enabled),
        "kokoro_available": bool(kokoro_status.get("available")),
        "kokoro_installed": bool(kokoro_status.get("installed")),
        "kokoro_model_files_present": bool(kokoro_status.get("model_files_present")),
        "elevenlabs_tts_available": bool(has_key and settings.elevenlabs_tts_fallback_enabled),
    }


async def _transcribe_elevenlabs(
    request: Request,
    *,
    filename: str,
    audio_bytes: bytes,
    content_type: str,
    fallback_from: str | None = None,
) -> dict[str, Any]:
    api_key = _elevenlabs_key(request)
    if not api_key:
        raise HTTPException(
            status_code=503,
            detail={"code": "no_voice_key", "message": "ElevenLabs API key is not configured"},
        )
    transport = getattr(request.app.state, "voice_http_transport", None)
    try:
        async with httpx.AsyncClient(timeout=20.0, transport=transport) as client:
            resp = await client.post(
                "https://api.elevenlabs.io/v1/speech-to-text",
                headers={"xi-api-key": api_key},
                files={"file": (filename, audio_bytes, content_type)},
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
        "Voice STT elevenlabs ok bytes=%d chars=%d dur=%.2fs fallback_from=%s",
        len(audio_bytes),
        len(transcript),
        dur,
        fallback_from or "",
    )
    out: dict[str, Any] = {
        "text": transcript,
        "language_code": str(data.get("language_code") or "en"),
        "audio_duration_secs": dur,
        "provider": "elevenlabs_scribe",
    }
    if fallback_from:
        out["fallback_from"] = fallback_from
    return out


@router.post("/api/voice/stt")
async def speech_to_text(
    request: Request,
    file: Annotated[UploadFile, File(...)],
) -> dict[str, Any]:
    """Transcribe audio via free local faster-whisper first, then optional ElevenLabs Scribe."""
    settings = _get_settings(request)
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

    if settings.stt_provider == "elevenlabs":
        return await _transcribe_elevenlabs(
            request,
            filename=filename,
            audio_bytes=audio_bytes,
            content_type=raw_ct,
        )

    if settings.stt_provider == "browser":
        raise HTTPException(
            status_code=503,
            detail={
                "code": "server_stt_disabled",
                "message": "Configured STT_PROVIDER is browser (client-side only)",
            },
        )

    # Primary: FREE local faster-whisper (CPU int8, tiny.en — ideal for 8 GB RAM)
    t0 = time.perf_counter()
    whisper_engine = _get_whisper_engine(request)
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(
                whisper_engine.transcribe,
                audio_bytes,
                filename=filename,
                settings=settings,
            ),
            timeout=25.0,
        )
        latency_ms = round((time.perf_counter() - t0) * 1000)
        if result.get("text"):
            record_activity("listening")
        logger.info(
            "Voice STT faster_whisper ok bytes=%d chars=%d dur=%.2fs latency_ms=%d",
            len(audio_bytes),
            len(result.get("text") or ""),
            float(result.get("audio_duration_secs") or 0.0),
            latency_ms,
        )
        return result
    except (TimeoutError, LocalSttError) as exc:
        err_code = "whisper_timeout" if isinstance(exc, TimeoutError) else exc.code
        can_fallback = bool(settings.elevenlabs_stt_fallback_enabled and _elevenlabs_key(request))
        if not can_fallback:
            raise HTTPException(
                status_code=504 if isinstance(exc, TimeoutError) else 503,
                detail={"code": err_code, "message": str(exc)},
            ) from exc
        logger.warning("Local Whisper STT failed (%s); falling back to ElevenLabs Scribe", err_code)
        return await _transcribe_elevenlabs(
            request,
            filename=filename,
            audio_bytes=audio_bytes,
            content_type=raw_ct,
            fallback_from="faster_whisper",
        )


async def _synthesize_kokoro(
    request: Request,
    *,
    text: str,
    voice: str | None,
    speed: float | None,
) -> Response:
    settings = _get_settings(request)
    engine = _get_kokoro_engine(request)
    t0 = time.perf_counter()
    try:
        wav_bytes, used_voice, sample_rate = await asyncio.wait_for(
            asyncio.to_thread(
                engine.synthesize,
                text,
                voice=voice,
                speed=speed,
                settings=settings,
            ),
            timeout=float(settings.kokoro_timeout_seconds),
        )
    except TimeoutError as exc:
        logger.warning("Kokoro TTS timed out after %.1fs", settings.kokoro_timeout_seconds)
        raise HTTPException(
            status_code=504,
            detail={
                "code": "kokoro_timeout",
                "message": "Local Kokoro TTS timed out",
            },
        ) from exc
    except KokoroTtsError as exc:
        status_code = 400 if exc.code == "empty_text" else 503
        raise HTTPException(
            status_code=status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except Exception as exc:  # noqa: BLE001
        logger.warning("Kokoro TTS unexpected error: %s", exc)
        raise HTTPException(
            status_code=503,
            detail={
                "code": "kokoro_synthesis_failed",
                "message": "Local Kokoro TTS synthesis failed",
            },
        ) from exc

    latency_ms = round((time.perf_counter() - t0) * 1000)
    logger.info(
        "Voice TTS kokoro ok voice=%s sr=%d bytes=%d latency_ms=%d",
        used_voice,
        sample_rate,
        len(wav_bytes),
        latency_ms,
    )
    return Response(
        content=wav_bytes,
        media_type="audio/wav",
        headers={
            "X-TTS-Provider": "kokoro",
            "X-TTS-Voice": used_voice,
            "X-TTS-Latency-Ms": str(latency_ms),
            "Cache-Control": "no-store",
        },
    )


async def _synthesize_elevenlabs(
    request: Request,
    *,
    clean_text: str,
    voice_id: str,
    fallback_from: str | None = None,
) -> Response:
    api_key = _elevenlabs_key(request)
    if not api_key:
        raise HTTPException(
            status_code=503,
            detail={"code": "no_voice_key", "message": "ElevenLabs API key is not configured"},
        )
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
        "text": clean_text[:1000],
        "model_id": "eleven_flash_v2_5",
        "voice_settings": {
            "stability": 0.5,
            "similarity_boost": 0.75,
        },
    }
    transport = getattr(request.app.state, "voice_http_transport", None)
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=15.0, transport=transport) as client:
            resp = await client.post(url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        logger.warning("Failed to connect to ElevenLabs TTS: %s", type(exc).__name__)
        raise HTTPException(
            status_code=502,
            detail={
                "code": "elevenlabs_connection_error",
                "message": "Could not reach voice synthesis provider",
            },
        ) from exc

    if resp.status_code != 200:
        logger.warning("ElevenLabs API error status_code=%s", resp.status_code)
        raise HTTPException(
            status_code=502 if resp.status_code >= 500 else resp.status_code,
            detail={
                "code": "elevenlabs_error",
                "message": "Voice synthesis provider returned an error",
            },
        )

    latency_ms = round((time.perf_counter() - t0) * 1000)
    resp_headers = {
        "X-TTS-Provider": "elevenlabs",
        "X-TTS-Latency-Ms": str(latency_ms),
        "Cache-Control": "no-store",
    }
    if fallback_from:
        resp_headers["X-TTS-Fallback-From"] = fallback_from
    return Response(content=resp.content, media_type="audio/mpeg", headers=resp_headers)


@router.post("/api/voice/tts")
async def text_to_speech(request: Request) -> Response:
    """Synthesize speech with Kokoro Local TTS primary and optional ElevenLabs fallback.

    Backward compatible with existing callers sending ``{"text": "..."}``.
    Optional fields:
      - ``provider``: ``"kokoro"`` | ``"elevenlabs"`` (explicit selection; skips
        cross-provider backend fallback so the frontend can execute the exact
        Kokoro -> Browser SpeechSynthesis -> ElevenLabs sequence).
      - ``voice``: Kokoro voice id (default from ``KOKORO_VOICE``).
      - ``speed``: Kokoro speech speed (``0.5`` – ``2.0``).
      - ``voice_id``: ElevenLabs voice id (default Rachel).
    """
    settings = _get_settings(request)
    try:
        payload: dict[str, Any] = await request.json()
    except Exception:
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_json", "message": "Request body must be valid JSON"},
        ) from None
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_payload", "message": "Request body must be a JSON object"},
        )

    raw_text = str(payload.get("text") or "").strip()
    clean_text = _clean_text_for_tts(raw_text)
    if not clean_text:
        raise HTTPException(
            status_code=400,
            detail={"code": "empty_text", "message": "No speakable text provided"},
        )

    speed_override: float | None = None
    if "speed" in payload and payload.get("speed") is not None:
        try:
            speed_val = float(payload["speed"])
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_speed", "message": "speed must be a number (0.5 - 2.0)"},
            ) from exc
        if not 0.5 <= speed_val <= 2.0:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_speed", "message": "speed must be between 0.5 and 2.0"},
            )
        speed_override = speed_val

    raw_provider = str(payload.get("provider") or "").strip().lower()
    if raw_provider and raw_provider not in _VALID_TTS_PROVIDERS:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_provider",
                "message": "provider must be one of: kokoro, browser, elevenlabs",
            },
        )

    voice_id = str(payload.get("voice_id") or DEFAULT_VOICE_ID).strip()
    if "voice_id" in payload and payload.get("voice_id") is not None:
        if not _VOICE_ID_RE.fullmatch(voice_id):
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_voice_id", "message": "Invalid voice_id format"},
            )
    kokoro_voice = str(payload.get("voice") or settings.kokoro_voice or "af_heart").strip()

    # Explicit provider selection (used by unified frontend TTS manager).
    if raw_provider == "elevenlabs":
        if not settings.elevenlabs_tts_fallback_enabled and settings.tts_provider != "elevenlabs":
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "elevenlabs_fallback_disabled",
                    "message": "ElevenLabs TTS fallback is disabled",
                },
            )
        return await _synthesize_elevenlabs(request, clean_text=clean_text, voice_id=voice_id)

    if raw_provider == "browser":
        raise HTTPException(
            status_code=400,
            detail={
                "code": "browser_provider_client_side",
                "message": "Browser SpeechSynthesis runs client-side",
            },
        )

    if raw_provider == "kokoro":
        return await _synthesize_kokoro(
            request,
            text=raw_text,
            voice=kokoro_voice,
            speed=speed_override,
        )

    # Implicit provider (legacy/direct API callers): respect TTS_PROVIDER + backend fallback.
    primary = (settings.tts_provider or "kokoro").strip().lower()
    if primary == "elevenlabs":
        return await _synthesize_elevenlabs(request, clean_text=clean_text, voice_id=voice_id)

    if primary == "browser":
        raise HTTPException(
            status_code=503,
            detail={
                "code": "server_tts_disabled",
                "message": "Configured TTS_PROVIDER is browser (client-side only)",
            },
        )

    # Primary = Kokoro; fall back to ElevenLabs only when enabled and configured.
    try:
        return await _synthesize_kokoro(
            request,
            text=raw_text,
            voice=kokoro_voice,
            speed=speed_override,
        )
    except HTTPException as kokoro_err:
        can_fallback = (
            bool(settings.tts_fallback_enabled)
            and bool(settings.elevenlabs_tts_fallback_enabled)
            and bool(_elevenlabs_key(request))
        )
        if not can_fallback:
            raise
        logger.warning(
            "Kokoro TTS failed (%s); falling back to ElevenLabs",
            (kokoro_err.detail or {}).get("code")
            if isinstance(kokoro_err.detail, dict)
            else kokoro_err.status_code,
        )
        try:
            return await _synthesize_elevenlabs(
                request,
                clean_text=clean_text,
                voice_id=voice_id,
                fallback_from="kokoro",
            )
        except HTTPException as el_err:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "all_tts_providers_failed",
                    "message": "All server TTS providers failed",
                    "kokoro_error": kokoro_err.detail,
                    "elevenlabs_error": el_err.detail,
                },
            ) from el_err
