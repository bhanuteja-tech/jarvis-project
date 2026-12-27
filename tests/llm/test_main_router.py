"""Tests for multi-provider task-aware MainLLMRouter, Ollama model precedence, and cooldowns."""

from __future__ import annotations

from typing import Any

from app.config.settings import Settings
from app.llm.base import AuthenticationFailedError, ProviderHTTPError
from app.llm.catalog import model_for_provider
from app.llm.main_router import MainLLMRouter, RouteTier, TaskContext, TaskKind, infer_task_kind
from app.llm.ollama import OllamaClient
from app.llm.resilience import (
    AUTH_OR_QUOTA_COOLDOWN_SECONDS,
    TRANSIENT_COOLDOWN_SECONDS,
    ProviderHealthTracker,
)


def _settings(**over: Any) -> Settings:
    base: dict[str, Any] = dict(
        jarvis_llm_provider="ollama",
        jarvis_llm_model="llama3.2:3b",
        ollama_model="qwen3.5:4b",
        openai_api_key="",
        openrouter_api_key="",
        deepseek_api_key="",
        moonshot_api_key="",
        gemini_api_key="",
        anthropic_api_key="",
        ollama_api_key="",
        jarvis_llm_privacy_preference="any",
    )
    base.update(over)
    return Settings(**base)


def _tracker() -> tuple[ProviderHealthTracker, list[float]]:
    now = [100.0]
    return ProviderHealthTracker(clock=lambda: now[0]), now


def test_ollama_model_env_wins_over_generic_model_and_never_leaks_cloud_slug() -> None:
    s1 = _settings(jarvis_llm_model="llama3.2:3b", ollama_model="qwen3.5:4b")
    assert model_for_provider("ollama", s1) == "llama3.2:3b"
    assert OllamaClient(s1).model_name == "llama3.2:3b"

    s_empty_generic = _settings(jarvis_llm_model="", ollama_model="qwen3.5:4b")
    assert model_for_provider("ollama", s_empty_generic) == "qwen3.5:4b"
    assert OllamaClient(s_empty_generic).model_name == "qwen3.5:4b"

    s2 = _settings(
        jarvis_llm_provider="openrouter",
        jarvis_llm_model="meta-llama/llama-3.3-70b-instruct",
        ollama_model="",
    )
    assert model_for_provider("ollama", s2) == "llama3.2:3b"

    s3 = _settings(
        jarvis_llm_provider="openrouter",
        jarvis_llm_model="meta-llama/llama-3.3-70b-instruct",
        ollama_model="qwen3.5:4b",
    )
    assert model_for_provider("ollama", s3) == "qwen3.5:4b"


def test_task_kind_inference() -> None:
    assert infer_task_kind(TaskContext(user_goal="open youtube")) == TaskKind.GENERAL
    assert infer_task_kind(TaskContext(user_goal="what is on my screen")) == TaskKind.VISION
    assert infer_task_kind(TaskContext(user_goal="debug this python script")) == TaskKind.CODING
    assert (
        infer_task_kind(TaskContext(user_goal="open youtube and then search for fastapi"))
        == TaskKind.DEEP_REASONING
    )
    assert (
        infer_task_kind(TaskContext(user_goal="open notepad", recovery_count=1))
        == TaskKind.DEEP_REASONING
    )


def test_local_first_picks_specialized_installed_ollama_models() -> None:
    tracker, _ = _tracker()
    installed = ["minicpm-v4.6:latest", "qwen3.5:4b", "qwen2.5-coder:3b", "llama3.2:3b"]
    router = MainLLMRouter(
        _settings(openrouter_api_key="sk-or-test"),
        health_tracker=tracker,
        installed_ollama_models=installed,
    )

    gen = router.route(TaskContext(user_goal="open notepad"))
    assert gen.tier == RouteTier.LOCAL_FAST
    assert gen.provider == "ollama"
    assert gen.model == "qwen3.5:4b"
    assert gen.fallback_provider == "openrouter"

    vis = router.route(TaskContext(user_goal="describe the screen"))
    assert vis.tier == RouteTier.LOCAL_FAST
    assert vis.provider == "ollama"
    assert vis.model == "minicpm-v4.6:latest"

    code = router.route(TaskContext(user_goal="write a python script to rename files"))
    assert code.tier == RouteTier.LOCAL_FAST
    assert code.provider == "ollama"
    assert code.model == "qwen2.5-coder:3b"


def test_cloud_escalation_prefers_best_configured_provider_per_task() -> None:
    tracker, _ = _tracker()
    settings = _settings(
        gemini_api_key="gem-key",
        anthropic_api_key="ant-key",
        openrouter_api_key="or-key",
        deepseek_api_key="ds-key",
    )
    router = MainLLMRouter(
        settings,
        health_tracker=tracker,
        installed_ollama_models=["qwen3.5:4b", "minicpm-v4.6:latest", "qwen2.5-coder:3b"],
    )

    # Compound deep reasoning -> Anthropic first, fallback chain includes Gemini/OpenAI/Ollama
    deep = router.route(
        TaskContext(user_goal="open chrome and then search for fastapi courses")
    )
    assert deep.tier == RouteTier.CLOUD_DEEP
    assert deep.provider == "anthropic"
    fb_names = [p for p, _ in deep.fallback_chain]
    assert "gemini" in fb_names
    assert "ollama" in fb_names

    # Vision escalation -> Gemini first
    vis_deep = router.route(
        TaskContext(user_goal="look at the screen and solve this", recovery_count=1)
    )
    assert vis_deep.tier == RouteTier.CLOUD_DEEP
    assert vis_deep.provider == "gemini"

    # Coding escalation -> DeepSeek first
    code_deep = router.route(
        TaskContext(user_goal="debug this python stack trace", recovery_count=1)
    )
    assert code_deep.tier == RouteTier.CLOUD_DEEP
    assert code_deep.provider == "deepseek"


def test_openrouter_402_cooldown_skips_dead_provider_and_stays_local() -> None:
    tracker, now = _tracker()
    settings = _settings(openrouter_api_key="or-key-empty-credits")
    router = MainLLMRouter(
        settings,
        health_tracker=tracker,
        installed_ollama_models=["qwen3.5:4b"],
    )

    # Simulate OpenRouter returning HTTP 402 Payment Required
    cd = router.record_failure(
        "openrouter",
        ProviderHTTPError("unexpected provider status (402)", status_code=402),
    )
    assert cd == AUTH_OR_QUOTA_COOLDOWN_SECONDS

    # Even a compound task skips OpenRouter during cooldown and runs on local Ollama!
    d = router.route(TaskContext(user_goal="open youtube and then search for fastapi"))
    assert d.tier == RouteTier.LOCAL_FAST
    assert d.provider == "ollama"
    assert d.model == "qwen3.5:4b"
    assert d.fallback_provider is None
    assert "cooling down" in d.reason.lower()

    # After cooldown expires, OpenRouter becomes eligible again
    now[0] += AUTH_OR_QUOTA_COOLDOWN_SECONDS + 1.0
    d2 = router.route(TaskContext(user_goal="open youtube and then search for fastapi"))
    assert d2.tier == RouteTier.CLOUD_DEEP
    assert d2.provider == "openrouter"


def test_auth_failure_and_transient_cooldowns() -> None:
    tracker, now = _tracker()
    assert tracker.record_failure("openai", AuthenticationFailedError("bad key")) == (
        AUTH_OR_QUOTA_COOLDOWN_SECONDS
    )
    assert not tracker.is_available("openai")
    tracker.record_success("openai")
    assert tracker.is_available("openai")

    assert tracker.record_failure("gemini", RuntimeError("timeout")) == TRANSIENT_COOLDOWN_SECONDS
    now[0] += TRANSIENT_COOLDOWN_SECONDS + 0.1
    assert tracker.is_available("gemini")


def test_privacy_local_never_routes_to_cloud() -> None:
    tracker, _ = _tracker()
    router = MainLLMRouter(
        _settings(
            jarvis_llm_privacy_preference="local",
            anthropic_api_key="ant-key",
            gemini_api_key="gem-key",
        ),
        health_tracker=tracker,
        installed_ollama_models=["qwen3.5:4b"],
    )
    d = router.route(
        TaskContext(user_goal="open youtube and then search for fastapi", recovery_count=2)
    )
    assert d.tier == RouteTier.LOCAL_FAST
    assert d.provider == "ollama"
    assert d.fallback_chain == ()
