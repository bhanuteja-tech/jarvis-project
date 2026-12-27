"""Offline unit tests for /api/voice/capabilities and /api/voice/stt.

Tests free local ``faster-whisper`` primary STT and optional ElevenLabs Scribe
fallback with mocks (zero downloads and zero network traffic in CI).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes.voice import router as voice_router
from app.config.settings import Settings
from app.voice.stt import LocalSttError, LocalWhisperSttEngine


class _FakeWhisperModel:
    def __init__(self, text: str = "open youtube", *, fail: str | None = None) -> None:
        self.text = text
        self.fail = fail
        self.calls = 0

    def transcribe(self, path: str, **kwargs: Any) -> tuple[list[Any], Any]:
        self.calls += 1
        if self.fail:
            raise RuntimeError(self.fail)
        return (
            [SimpleNamespace(text=self.text)],
            SimpleNamespace(language="en", duration=1.2),
        )


def _client(
    *,
    elevenlabs_key: str = "",
    stt_provider: str = "faster_whisper",
    whisper_engine: LocalWhisperSttEngine | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> TestClient:
    app = FastAPI()
    app.state.settings = Settings(
        stt_provider=stt_provider,
        elevenlabs_api_key=elevenlabs_key,
        elevenlabs_stt_fallback_enabled=True,
    )
    if whisper_engine is not None:
        app.state.whisper_engine = whisper_engine
    if transport is not None:
        app.state.voice_http_transport = transport
    app.include_router(voice_router)
    return TestClient(app)


def test_voice_capabilities_prefers_free_faster_whisper_without_leaking_key() -> None:
    secret = "sk_super_secret_test_key"
    w_eng = LocalWhisperSttEngine(factory=lambda m, d, c: _FakeWhisperModel())
    c = _client(elevenlabs_key=secret, stt_provider="faster_whisper", whisper_engine=w_eng)
    r = c.get("/api/voice/capabilities")
    assert r.status_code == 200
    d = r.json()
    assert d["stt_available"] is True
    assert d["whisper_model"] == "tiny.en"
    assert d["elevenlabs_stt_available"] is True
    assert secret not in r.text


def test_stt_empty_audio_and_no_providers_fail_cleanly() -> None:
    bad_w = LocalWhisperSttEngine(
        factory=lambda m, d, c: (_ for _ in ()).throw(
            LocalSttError("not installed", code="whisper_not_installed")
        )
    )
    c = _client(elevenlabs_key="", whisper_engine=bad_w)
    r_empty = c.post("/api/voice/stt", files={"file": ("a.webm", b"", "audio/webm")})
    assert r_empty.status_code == 400
    assert r_empty.json()["detail"]["code"] == "empty_audio"

    r_no_prov = c.post("/api/voice/stt", files={"file": ("a.webm", b"abc", "audio/webm")})
    assert r_no_prov.status_code == 503
    assert r_no_prov.json()["detail"]["code"] == "whisper_not_installed"


def test_stt_uses_local_faster_whisper_primary() -> None:
    model = _FakeWhisperModel("system status")
    w_eng = LocalWhisperSttEngine(factory=lambda m, d, c: model)
    called_el = {"count": 0}

    def el_handler(req: httpx.Request) -> httpx.Response:
        called_el["count"] += 1
        return httpx.Response(200, json={"text": "should not be used"})

    c = _client(
        elevenlabs_key="el-key",
        whisper_engine=w_eng,
        transport=httpx.MockTransport(el_handler),
    )
    r = c.post("/api/voice/stt", files={"file": ("u.webm", b"RIFF0000WAVE", "audio/webm")})
    assert r.status_code == 200
    assert r.json() == {
        "text": "system status",
        "language_code": "en",
        "audio_duration_secs": 1.2,
        "provider": "faster_whisper",
    }
    assert model.calls == 1
    assert called_el["count"] == 0


def test_stt_falls_back_to_elevenlabs_scribe_when_whisper_fails() -> None:
    seen: dict[str, str] = {}

    def el_handler(req: httpx.Request) -> httpx.Response:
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

    w_fail = LocalWhisperSttEngine(factory=lambda m, d, c: _FakeWhisperModel(fail="boom"))
    c = _client(
        elevenlabs_key="mock-el-key",
        whisper_engine=w_fail,
        transport=httpx.MockTransport(el_handler),
    )
    r = c.post("/api/voice/stt", files={"file": ("u.webm", b"RIFF0000WAVE", "audio/webm")})
    assert r.status_code == 200
    assert seen["url"].endswith("/v1/speech-to-text")
    assert seen["key"] == "mock-el-key"
    assert r.json() == {
        "text": "open youtube and search fastapi",
        "language_code": "en",
        "audio_duration_secs": 1.4,
        "provider": "elevenlabs_scribe",
        "fallback_from": "faster_whisper",
    }
