"""Offline unit tests for /api/voice/capabilities and /api/voice/stt (ElevenLabs Scribe)."""

from __future__ import annotations

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes.voice import router as voice_router
from app.config.settings import Settings


def _client(
    elevenlabs_key: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> TestClient:
    app = FastAPI()
    app.state.settings = Settings(elevenlabs_api_key=elevenlabs_key)
    if transport is not None:
        app.state.voice_http_transport = transport
    app.include_router(voice_router)
    return TestClient(app)


def test_voice_capabilities_reports_provider_without_leaking_key() -> None:
    secret = "sk_super_secret_test_key"
    c_on = _client(secret)
    r_on = c_on.get("/api/voice/capabilities")
    assert r_on.status_code == 200
    d_on = r_on.json()
    assert d_on["stt_available"] is True
    assert d_on["stt_provider"] == "elevenlabs_scribe"
    assert secret not in r_on.text

    c_off = _client("")
    r_off = c_off.get("/api/voice/capabilities")
    assert r_off.status_code == 200
    d_off = r_off.json()
    assert d_off["stt_available"] is False
    assert d_off["stt_provider"] == "browser"


def test_stt_requires_key_and_rejects_empty_audio() -> None:
    c_no_key = _client("")
    r = c_no_key.post("/api/voice/stt", files={"file": ("a.webm", b"abc", "audio/webm")})
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "no_voice_key"

    c_ok = _client("test-key")
    r_empty = c_ok.post("/api/voice/stt", files={"file": ("a.webm", b"", "audio/webm")})
    assert r_empty.status_code == 400
    assert r_empty.json()["detail"]["code"] == "empty_audio"


def test_stt_transcribes_via_elevenlabs_scribe_mock() -> None:
    seen: dict[str, str] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["key"] = req.headers.get("xi-api-key", "")
        return httpx.Response(
            200,
            json={
                "text": "open youtube and search fastapi",
                "language_code": "en",
                "audio_duration_secs": 1.4,
            },
        )

    c = _client("mock-el-key", transport=httpx.MockTransport(handler))
    r = c.post("/api/voice/stt", files={"file": ("u.webm", b"RIFF0000WAVE", "audio/webm")})
    assert r.status_code == 200
    assert seen["url"].endswith("/v1/speech-to-text")
    assert seen["key"] == "mock-el-key"
    assert r.json() == {
        "text": "open youtube and search fastapi",
        "language_code": "en",
        "audio_duration_secs": 1.4,
        "provider": "elevenlabs_scribe",
    }
