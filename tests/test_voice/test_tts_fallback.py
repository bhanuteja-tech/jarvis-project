"""Offline tests for Kokoro Local TTS engine and POST /api/voice/tts fallback chain.

All Kokoro inference and ElevenLabs HTTP calls are mocked — zero model
downloads and zero network traffic during CI.
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
import wave
from io import BytesIO
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes.voice import router as voice_router
from app.config.settings import Settings
from app.voice.tts import (
    KokoroTtsEngine,
    KokoroTtsError,
    chunk_text_for_tts,
    clean_text_for_tts,
    resolve_kokoro_lang,
)


def _sine_samples(count: int = 2400) -> list[float]:
    return [0.2 * math.sin(2.0 * math.pi * 440.0 * i / 24000.0) for i in range(count)]


class FakeKokoroModel:
    """Deterministic in-memory mock matching ``kokoro_onnx.Kokoro.create``."""

    def __init__(
        self,
        *,
        fail_msg: str | None = None,
        delay_seconds: float = 0.0,
    ) -> None:
        self.fail_msg = fail_msg
        self.delay_seconds = delay_seconds
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def create(
        self,
        text: str,
        *,
        voice: str = "af_heart",
        speed: float = 1.0,
        lang: str = "en-us",
    ) -> tuple[list[float], int]:
        if self.delay_seconds > 0:
            time.sleep(self.delay_seconds)
        with self._lock:
            self.calls.append({"text": text, "voice": voice, "speed": speed, "lang": lang})
        if self.fail_msg:
            raise RuntimeError(self.fail_msg)
        return _sine_samples(max(240, len(text) * 20)), 24000


def _make_app(
    *,
    settings: Settings | None = None,
    engine: KokoroTtsEngine | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    app = FastAPI()
    app.state.settings = settings or Settings(
        tts_provider="kokoro",
        tts_fallback_enabled=True,
        kokoro_voice="af_heart",
        kokoro_speed=1.0,
        kokoro_timeout_seconds=2.0,
        elevenlabs_tts_fallback_enabled=True,
        elevenlabs_api_key="",
    )
    if engine is not None:
        app.state.kokoro_engine = engine
    if transport is not None:
        app.state.voice_http_transport = transport
    app.include_router(voice_router)
    return app


def _wav_duration_seconds(wav_bytes: bytes) -> float:
    with wave.open(BytesIO(wav_bytes), "rb") as wf:
        return wf.getnframes() / float(wf.getframerate())


def test_clean_and_chunk_long_text_and_voice_lang_mapping() -> None:
    assert resolve_kokoro_lang("af_heart") == "en-us"
    assert resolve_kokoro_lang("bf_emma") == "en-gb"
    assert resolve_kokoro_lang("hf_alpha") == "hi"
    assert resolve_kokoro_lang("unknown") == "en-us"

    dirty = "Here is code ```print(1)``` and `x` plus [docs](https://example.com) #title."
    cleaned = clean_text_for_tts(dirty)
    assert "print" not in cleaned
    assert "https://" not in cleaned
    assert "docs" in cleaned

    long_text = " ".join(
        f"Sentence number {i} explains how local speech synthesis chunks long replies cleanly."
        for i in range(1, 10)
    )
    chunks = chunk_text_for_tts(long_text, max_chars=180)
    assert len(chunks) >= 3
    assert all(len(c) <= 180 for c in chunks)
    assert "Sentence number 1" in chunks[0]
    assert "Sentence number 9" in chunks[-1]


def test_kokoro_successful_synthesis_returns_valid_wav_and_headers() -> None:
    model = FakeKokoroModel()
    engine = KokoroTtsEngine(factory=lambda m, v: model)
    client = TestClient(_make_app(engine=engine))

    r = client.post("/api/voice/tts", json={"text": "Hello from local Kokoro!", "speed": 1.15})
    assert r.status_code == 200
    assert r.headers["content-type"] == "audio/wav"
    assert r.headers["x-tts-provider"] == "kokoro"
    assert r.headers["x-tts-voice"] == "af_heart"
    assert r.content[:4] == b"RIFF"
    assert _wav_duration_seconds(r.content) > 0.01
    assert model.calls[0]["speed"] == 1.15
    assert engine.init_count == 1


def test_kokoro_long_text_chunking_concatenates_all_chunks() -> None:
    model = FakeKokoroModel()
    engine = KokoroTtsEngine(factory=lambda m, v: model)
    client = TestClient(_make_app(engine=engine))

    long_text = " ".join(
        f"This is sentence {i} designed to verify multi chunk Kokoro synthesis works seamlessly."
        for i in range(1, 9)
    )
    r = client.post("/api/voice/tts", json={"text": long_text, "provider": "kokoro"})
    assert r.status_code == 200
    assert len(model.calls) >= 2
    assert _wav_duration_seconds(r.content) > 0.5


def test_kokoro_init_failure_and_cooldown() -> None:
    attempts = {"count": 0}
    now = [10.0]

    def bad_factory(m: str, v: str) -> Any:
        attempts["count"] += 1
        raise KokoroTtsError("model files missing", code="kokoro_model_missing")

    engine = KokoroTtsEngine(factory=bad_factory, clock=lambda: now[0])
    client = TestClient(_make_app(engine=engine))

    r1 = client.post("/api/voice/tts", json={"text": "Hi", "provider": "kokoro"})
    r2 = client.post("/api/voice/tts", json={"text": "Hi", "provider": "kokoro"})
    assert r1.status_code == 503
    assert r1.json()["detail"]["code"] == "kokoro_model_missing"
    assert r2.status_code == 503
    # Cached failure cooldown prevents hammering disk/import on every request
    assert attempts["count"] == 1


def test_kokoro_inference_failure_returns_503() -> None:
    engine = KokoroTtsEngine(factory=lambda m, v: FakeKokoroModel(fail_msg="boom"))
    client = TestClient(_make_app(engine=engine))

    r = client.post("/api/voice/tts", json={"text": "Hello", "provider": "kokoro"})
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "kokoro_synthesis_failed"


def test_kokoro_timeout_returns_504() -> None:
    engine = KokoroTtsEngine(factory=lambda m, v: FakeKokoroModel(delay_seconds=0.8))
    settings = Settings(
        tts_provider="kokoro",
        tts_fallback_enabled=False,
        kokoro_timeout_seconds=1.0,
        elevenlabs_api_key="",
    )
    # Override timeout tight for fast deterministic test
    settings.kokoro_timeout_seconds = 0.08
    client = TestClient(_make_app(settings=settings, engine=engine))

    r = client.post("/api/voice/tts", json={"text": "Hello", "provider": "kokoro"})
    assert r.status_code == 504
    assert r.json()["detail"]["code"] == "kokoro_timeout"


def test_explicit_kokoro_does_not_bypass_browser_fallback_to_elevenlabs() -> None:
    called_el = {"count": 0}

    def el_handler(req: httpx.Request) -> httpx.Response:
        called_el["count"] += 1
        return httpx.Response(200, content=b"ID3fake")

    engine = KokoroTtsEngine(factory=lambda m, v: FakeKokoroModel(fail_msg="down"))
    settings = Settings(
        tts_provider="kokoro",
        tts_fallback_enabled=True,
        elevenlabs_tts_fallback_enabled=True,
        elevenlabs_api_key="test-el-key",
    )
    client = TestClient(
        _make_app(settings=settings, engine=engine, transport=httpx.MockTransport(el_handler))
    )

    r = client.post("/api/voice/tts", json={"text": "Hello", "provider": "kokoro"})
    assert r.status_code == 503
    assert called_el["count"] == 0


def test_implicit_tts_falls_back_to_elevenlabs_and_handles_all_unavailable() -> None:
    def el_ok(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"ID3mp3bytes")

    engine = KokoroTtsEngine(factory=lambda m, v: FakeKokoroModel(fail_msg="down"))
    settings = Settings(
        tts_provider="kokoro",
        tts_fallback_enabled=True,
        elevenlabs_tts_fallback_enabled=True,
        elevenlabs_api_key="test-el-key",
    )
    c_ok = TestClient(
        _make_app(settings=settings, engine=engine, transport=httpx.MockTransport(el_ok))
    )
    r_fb = c_ok.post("/api/voice/tts", json={"text": "Hello fallback"})
    assert r_fb.status_code == 200
    assert r_fb.headers["content-type"] == "audio/mpeg"
    assert r_fb.headers["x-tts-provider"] == "elevenlabs"
    assert r_fb.headers["x-tts-fallback-from"] == "kokoro"

    # Now make ElevenLabs fail too -> structured 503 all_tts_providers_failed
    def el_fail(req: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "bad"})

    c_fail = TestClient(
        _make_app(settings=settings, engine=engine, transport=httpx.MockTransport(el_fail))
    )
    r_all = c_fail.post("/api/voice/tts", json={"text": "Hello fail"})
    assert r_all.status_code == 503
    assert r_all.json()["detail"]["code"] == "all_tts_providers_failed"


def test_explicit_elevenlabs_provider_works_and_respects_flag() -> None:
    def el_ok(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"ID3mp3")

    settings = Settings(
        tts_provider="kokoro",
        elevenlabs_tts_fallback_enabled=True,
        elevenlabs_api_key="test-el-key",
    )
    client = TestClient(
        _make_app(settings=settings, transport=httpx.MockTransport(el_ok))
    )
    r = client.post("/api/voice/tts", json={"text": "Hi", "provider": "elevenlabs"})
    assert r.status_code == 200
    assert r.headers["x-tts-provider"] == "elevenlabs"

    settings_off = Settings(
        tts_provider="kokoro",
        elevenlabs_tts_fallback_enabled=False,
        elevenlabs_api_key="test-el-key",
    )
    c_off = TestClient(_make_app(settings=settings_off))
    r_off = c_off.post("/api/voice/tts", json={"text": "Hi", "provider": "elevenlabs"})
    assert r_off.status_code == 503
    assert r_off.json()["detail"]["code"] == "elevenlabs_fallback_disabled"


@pytest.mark.parametrize(
    "body,expected_code",
    [
        ({"text": "   "}, "empty_text"),
        ({"text": "```code only```"}, "empty_text"),
        ({"text": "Hello", "speed": 5.0}, "invalid_speed"),
        ({"text": "Hello", "speed": "fast"}, "invalid_speed"),
        ({"text": "Hello", "provider": "unknown"}, "invalid_provider"),
        ({"text": "Hello", "provider": "browser"}, "browser_provider_client_side"),
        ({"text": "Hello", "provider": "elevenlabs", "voice_id": "../bad"}, "invalid_voice_id"),
    ],
)
def test_invalid_inputs_return_400(body: dict[str, Any], expected_code: str) -> None:
    settings = Settings(elevenlabs_api_key="k", elevenlabs_tts_fallback_enabled=True)
    client = TestClient(_make_app(settings=settings))
    r = client.post("/api/voice/tts", json=body)
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == expected_code


def test_invalid_json_returns_400() -> None:
    client = TestClient(_make_app())
    r = client.post(
        "/api/voice/tts",
        content=b"{not-json",
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "invalid_json"


@pytest.mark.asyncio
async def test_concurrent_requests_initialize_singleton_once() -> None:
    init_calls = {"count": 0}
    init_lock = threading.Lock()
    model = FakeKokoroModel(delay_seconds=0.02)

    def factory(m: str, v: str) -> FakeKokoroModel:
        time.sleep(0.03)
        with init_lock:
            init_calls["count"] += 1
        return model

    engine = KokoroTtsEngine(factory=factory)
    app = _make_app(engine=engine)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        responses = await asyncio.gather(
            *[
                client.post("/api/voice/tts", json={"text": f"Concurrent reply {i}."})
                for i in range(5)
            ]
        )

    assert all(r.status_code == 200 for r in responses)
    assert all(r.content[:4] == b"RIFF" for r in responses)
    assert init_calls["count"] == 1
    assert engine.init_count == 1


def test_capabilities_includes_tts_metadata_without_leaking_secret() -> None:
    secret = "sk_secret_value_should_never_appear"
    engine = KokoroTtsEngine(factory=lambda m, v: FakeKokoroModel())
    settings = Settings(
        tts_provider="kokoro",
        tts_fallback_enabled=True,
        elevenlabs_tts_fallback_enabled=True,
        elevenlabs_api_key=secret,
    )
    client = TestClient(_make_app(settings=settings, engine=engine))
    r = client.get("/api/voice/capabilities")
    assert r.status_code == 200
    data = r.json()
    assert data["stt_available"] is True
    assert data["tts_provider"] == "kokoro"
    assert data["tts_fallback_enabled"] is True
    assert data["elevenlabs_tts_available"] is True
    assert "kokoro_available" in data
    assert secret not in r.text
