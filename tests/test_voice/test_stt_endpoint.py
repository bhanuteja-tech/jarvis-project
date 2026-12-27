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
        whisper_model="base.en",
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
    assert d["whisper_model"] == "base.en"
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


def test_whisper_filter_drops_silence_hallucinations_and_keeps_speech() -> None:
    from app.voice.stt import _filter_whisper_segments

    segs = [
        SimpleNamespace(text="You.", no_speech_prob=0.55, avg_logprob=-0.95),
        SimpleNamespace(text="Thank you for watching.", no_speech_prob=0.50, avg_logprob=-0.70),
        SimpleNamespace(text="Hi Jarvis.", no_speech_prob=0.05, avg_logprob=-0.25),
        SimpleNamespace(text="mumble garble", no_speech_prob=0.10, avg_logprob=-1.50),
        SimpleNamespace(text="phantom noise", no_speech_prob=0.82, avg_logprob=-0.40),
        SimpleNamespace(text="Thank you!", no_speech_prob=0.05, avg_logprob=-0.20),
    ]
    assert _filter_whisper_segments(segs) == "Hi Jarvis. Thank you!"


def test_whisper_transcribe_passes_prompt_and_anti_hallucination_kwargs() -> None:
    seen_kwargs: dict[str, Any] = {}

    class _SpyModel:
        def transcribe(self, audio: Any, **kwargs: Any) -> tuple[list[Any], Any]:
            seen_kwargs.update(kwargs)
            return (
                [SimpleNamespace(text="Hi Jarvis.", no_speech_prob=0.04, avg_logprob=-0.2)],
                SimpleNamespace(language="en", duration=0.9),
            )

    w_eng = LocalWhisperSttEngine(factory=lambda m, d, c: _SpyModel())
    c = _client(elevenlabs_key="", whisper_engine=w_eng)
    r = c.post("/api/voice/stt", files={"file": ("u.webm", b"RIFF0000WAVE", "audio/webm")})
    assert r.status_code == 200
    assert r.json()["text"] == "Hi Jarvis."
    assert "Jarvis" in str(seen_kwargs.get("initial_prompt", ""))
    assert seen_kwargs.get("condition_on_previous_text") is False
    assert seen_kwargs.get("temperature") == 0.0
    assert seen_kwargs.get("beam_size") == 2
    assert seen_kwargs.get("best_of") == 1
    assert seen_kwargs.get("without_timestamps") is True
    assert seen_kwargs.get("vad_filter") is True


def test_voice_activity_beacon_is_zero_pii_and_monotonic() -> None:
    from app.api.routes.voice import record_activity

    c = _client(elevenlabs_key="")
    r1 = c.get("/api/voice/activity")
    assert r1.status_code == 200
    s1 = r1.json()["seq"]
    record_activity("listening")
    r2 = c.get("/api/voice/activity")
    assert r2.status_code == 200
    assert r2.json()["seq"] == s1 + 1
    assert set(r2.json().keys()) == {"seq", "state", "updated_at"}


def test_system0_direct_conversational_replies() -> None:
    from app.computer.agent import LLMComputerAgent

    agent = LLMComputerAgent()
    for phrase in ("hi jarvis", "Hello!", "Hey Jarvis", "good morning"):
        dec = agent._system0_deterministic_decision(phrase)
        assert dec is not None
        assert dec["decision"] == "complete"
        assert "jarvis" in dec["response"].lower()

    assert agent._system0_deterministic_decision("how are you")["decision"] == "complete"
    assert agent._system0_deterministic_decision("can you hear me")["decision"] == "complete"
    assert agent._system0_deterministic_decision("what time is it")["decision"] == "complete"
    assert agent._system0_deterministic_decision("thank you jarvis")["decision"] == "complete"


def test_orchestrator_immediate_ack_skips_greetings_and_unknown_text() -> None:
    from app.jarvis.orchestrator import JarvisOrchestrator

    assert JarvisOrchestrator._get_immediate_ack("hi jarvis") is None
    assert JarvisOrchestrator._get_immediate_ack("hello") is None
    assert JarvisOrchestrator._get_immediate_ack("how are you") is None
    assert JarvisOrchestrator._get_immediate_ack("Hi, I wish") is None
    assert JarvisOrchestrator._get_immediate_ack("open youtube") == "Opening YouTube."
    assert JarvisOrchestrator._get_immediate_ack("open chrome") == "Opening Chrome."


def test_orchestrator_keeps_new_voice_turn_generation_valid_after_cancel() -> None:
    """Regression: cancelling an active task bumped agent.current_generation
    above the client's next voice turn generation, silently dropping replies.
    """
    import asyncio
    from types import SimpleNamespace

    from app.jarvis.orchestrator import JarvisOrchestrator

    emitted: list[dict[str, Any]] = []

    async def fake_send(env: dict[str, Any]) -> None:
        emitted.append(env)

    class _FakeAgent:
        def __init__(self) -> None:
            self.current_generation = 2
            self.state = SimpleNamespace(pending_confirmation=None)

        def cancel_current_task(self) -> None:
            self.current_generation += 1

        async def run(self, text: str, generation: int | None = None, **kwargs: Any):
            if generation is not None and generation < self.current_generation:
                yield {"agent_event_type": "stale_result_dropped", "generation": generation}
                return
            yield {
                "agent_event_type": "response",
                "text": "Hi! I'm Jarvis and I'm listening.",
                "generation": generation,
                "verified": True,
            }
            yield {"agent_event_type": "task_completed", "generation": generation, "verified": True}

    async def run_test() -> None:
        from app.config.settings import Settings
        from app.jarvis.sessions import InMemorySessionStore

        store = InMemorySessionStore()
        session = store.get_or_create("voice-gen-sync-test")
        session.mode = "computer"
        session.computer_agent = _FakeAgent()
        orch = JarvisOrchestrator(Settings(jarvis_assistant_llm_enabled=False), session_store=store)
        await orch.handle_message(
            session,
            {"type": "voice_turn", "text": "Hi Jarvis", "generation": 1},
            send=fake_send,
        )
        if orch._current_task is not None:
            await asyncio.wait_for(orch._current_task, timeout=5.0)

    asyncio.run(run_test())
    assistant_msgs = [e for e in emitted if e.get("type") == "assistant_message"]
    assert assistant_msgs, f"expected reply, got {[e.get('type') for e in emitted]}"
    assert "listening" in assistant_msgs[-1]["data"]["text"].lower()
    assert assistant_msgs[-1]["data"]["generation"] >= 2
    assert not any(
        e.get("data", {}).get("text") == "Sure — on it." for e in emitted
    )
