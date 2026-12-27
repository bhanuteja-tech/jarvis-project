"""Main LLM Dynamic Router for JARVIS.

Task-aware, cooldown-aware routing across local Ollama models and optional
cloud API-key providers (Gemini, OpenRouter, OpenAI, Anthropic, DeepSeek,
Moonshot):

1. LOCAL_FAST:  Local Ollama — default for everyday single-step/medium computer
                control, zero API cost, low latency, full privacy.
                Selects specialized local models when known to be installed:
                - vision:  minicpm-v4.6:latest (fallback: qwen2.5vl / llava)
                - coding:  qwen2.5-coder:3b (fallback: qwen3.5:4b / llama3.2:3b)
                - general: qwen3.5:4b (fallback: qwen2.5-coder:3b / llama3.2:3b)
2. CLOUD_DEEP:  Best configured & healthy cloud provider for the task when
                recovery, deep multi-step planning, compound goals, coding, or
                vision warrants cloud capacity. Automatically skips providers
                on cooldown (e.g. HTTP 402 exhausted credits or 401 bad key).

``route()`` is strictly pure/in-memory — it never performs network I/O.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.config.settings import Settings, get_settings
from app.llm.catalog import build_provider_client, is_provider_configured, model_for_provider
from app.llm.decision_engine import DecisionResult
from app.llm.resilience import ProviderHealthTracker, default_provider_health

logger = logging.getLogger(__name__)


class RouteTier(StrEnum):
    LOCAL_FAST = "LOCAL_FAST"
    CLOUD_DEEP = "CLOUD_DEEP"


class TaskKind(StrEnum):
    FAST = "fast"
    GENERAL = "general"
    CODING = "coding"
    VISION = "vision"
    DEEP_REASONING = "deep_reasoning"


# Cloud escalation preferences by task kind (only configured + healthy providers win).
_CLOUD_PRIORITY_BY_TASK: dict[TaskKind, tuple[str, ...]] = {
    TaskKind.VISION: ("gemini", "openrouter", "openai", "anthropic", "moonshot"),
    TaskKind.CODING: ("deepseek", "anthropic", "openai", "openrouter", "gemini", "moonshot"),
    TaskKind.DEEP_REASONING: (
        "anthropic",
        "gemini",
        "openai",
        "deepseek",
        "openrouter",
        "moonshot",
    ),
    TaskKind.GENERAL: ("gemini", "openrouter", "openai", "deepseek", "anthropic", "moonshot"),
    TaskKind.FAST: ("gemini", "openrouter", "openai", "deepseek", "anthropic", "moonshot"),
}

# Local Ollama specialization preferences when installed model list is known.
_OLLAMA_MODELS_BY_TASK: dict[TaskKind, tuple[str, ...]] = {
    TaskKind.VISION: (
        "minicpm-v4.6:latest",
        "minicpm-v4.6",
        "minicpm-v",
        "qwen2.5vl",
        "qwen2.5-vl",
        "llama3.2-vision",
        "llava",
    ),
    TaskKind.CODING: (
        "qwen2.5-coder:3b",
        "qwen2.5-coder",
        "deepseek-coder",
        "qwen3.5:4b",
        "qwen3.5",
        "llama3.2:3b",
    ),
    TaskKind.DEEP_REASONING: (
        "qwen3.5:4b",
        "qwen3.5",
        "qwen2.5-coder:3b",
        "llama3.2:3b",
        "gemma2:2b",
    ),
    TaskKind.GENERAL: (
        "qwen3.5:4b",
        "qwen3.5",
        "qwen2.5-coder:3b",
        "llama3.2:3b",
        "gemma2:2b",
    ),
    TaskKind.FAST: (
        "qwen3.5:4b",
        "qwen3.5",
        "llama3.2:3b",
        "gemma2:2b",
        "qwen2.5-coder:3b",
    ),
}

_CODING_RE = re.compile(
    r"\b(code|script|python|javascript|typescript|debug|stack\s*trace|refactor|sql|regex|api|bug|git\s+diff|compile|pytest|function|dockerfile|yaml)\b",
    re.IGNORECASE,
)
_VISION_RE = re.compile(
    r"\b(screenshot|what(?:'s| is) on (?:my )?screen|describe (?:the )?screen"
    r"|look at (?:the )?screen|read (?:the )?screen|ocr|image)\b",
    re.IGNORECASE,
)
_COMPOUND_MARKERS: tuple[str, ...] = (
    " and then ",
    " after that ",
    " followed by ",
    ", then ",
)


def _pick_installed_ollama_model(
    installed: tuple[str, ...] | list[str],
    preferences: tuple[str, ...],
) -> str | None:
    if not installed:
        return None
    lower_map = {m.lower(): m for m in installed}
    for pref in preferences:
        p = pref.lower()
        if p in lower_map:
            return lower_map[p]
        for low, orig in lower_map.items():
            if low.startswith(p) or p in low:
                return orig
    return None


@dataclass
class TaskContext:
    """Rich task context inspected by MainLLMRouter to determine execution tier."""

    user_goal: str
    conversation_history: list[dict[str, str]] = field(default_factory=list)
    recent_actions: list[dict[str, Any]] = field(default_factory=list)
    step_count: int = 0
    recovery_count: int = 0
    last_error: str | None = None
    laya_decision: DecisionResult | None = None
    typed_context_size: int = 0
    is_ambiguous: bool = False
    requires_deep_reasoning: bool = False
    is_vision: bool = False
    task_kind: TaskKind | str | None = None
    force_tier: RouteTier | None = None


@dataclass(frozen=True)
class ModelRouteDecision:
    """Outcome of model routing."""

    tier: RouteTier
    provider: str
    model: str
    reason: str
    fallback_provider: str | None = None
    fallback_model: str | None = None
    task_kind: str = TaskKind.GENERAL.value
    fallback_chain: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier.value,
            "provider": self.provider,
            "model": self.model,
            "reason": self.reason,
            "task_kind": self.task_kind,
            "fallback_provider": self.fallback_provider,
            "fallback_model": self.fallback_model,
            "fallback_chain": [
                {"provider": p, "model": m} for p, m in self.fallback_chain
            ],
        }


def infer_task_kind(context: TaskContext) -> TaskKind:
    """Classify the task deterministically without any network or LLM call."""
    if context.task_kind is not None:
        raw = (
            context.task_kind.value
            if isinstance(context.task_kind, TaskKind)
            else str(context.task_kind).strip().lower()
        )
        for kind in TaskKind:
            if kind.value == raw:
                return kind

    goal = (context.user_goal or "").strip()
    if context.is_vision or _VISION_RE.search(goal):
        return TaskKind.VISION

    if _CODING_RE.search(goal):
        return TaskKind.CODING

    is_compound = any(marker in goal.lower() for marker in _COMPOUND_MARKERS)
    if (
        (context.recovery_count or 0) > 0
        or context.last_error
        or context.requires_deep_reasoning
        or is_compound
        or len(goal) > 160
        or len(context.conversation_history or []) > 8
        or (context.step_count or 0) > 3
        or (
            context.is_ambiguous
            and context.laya_decision is not None
            and not context.laya_decision.is_confident
        )
    ):
        return TaskKind.DEEP_REASONING

    return TaskKind.GENERAL


class MainLLMRouter:
    """Dynamic multi-provider LLM router balancing local autonomy and cloud depth."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        health_tracker: ProviderHealthTracker | None = None,
        installed_ollama_models: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._health = health_tracker if health_tracker is not None else default_provider_health
        self._installed_ollama_models: tuple[str, ...] | None = (
            tuple(installed_ollama_models) if installed_ollama_models is not None else None
        )

    def set_installed_ollama_models(self, models: list[str] | tuple[str, ...]) -> None:
        """Cache locally installed Ollama tags so routing selects task-specific models."""
        self._installed_ollama_models = tuple(str(m) for m in models if m)

    def refresh_installed_ollama_models(self, *, timeout: float = 2.0) -> tuple[str, ...]:
        """Probe local Ollama ``/api/tags`` explicitly (never called inside ``route()``)."""
        from app.llm.ollama_endpoint import resolve_ollama_base_url
        from app.llm.vision_provider import detect_ollama_models

        info = detect_ollama_models(resolve_ollama_base_url(self._settings), timeout=timeout)
        models = tuple(info.get("models") or ())
        if models:
            self._installed_ollama_models = models
        return models

    def record_success(self, provider: str) -> None:
        self._health.record_success(provider)

    def record_failure(self, provider: str, error: BaseException | int | None = None) -> float:
        return self._health.record_failure(provider, error)

    def health_snapshot(self) -> dict[str, dict[str, Any]]:
        return self._health.snapshot()

    def _ollama_model(self, task_kind: TaskKind) -> str:
        if self._installed_ollama_models:
            prefs = _OLLAMA_MODELS_BY_TASK.get(task_kind, _OLLAMA_MODELS_BY_TASK[TaskKind.GENERAL])
            picked = _pick_installed_ollama_model(self._installed_ollama_models, prefs)
            if picked:
                return picked
        return model_for_provider("ollama", self._settings)

    def _configured_cloud_chain(self, task_kind: TaskKind) -> list[str]:
        priority = _CLOUD_PRIORITY_BY_TASK.get(task_kind, _CLOUD_PRIORITY_BY_TASK[TaskKind.GENERAL])
        return [name for name in priority if is_provider_configured(name, self._settings)]

    def _healthy_only(self, providers: list[str]) -> list[str]:
        return [name for name in providers if self._health.is_available(name)]

    def route(self, context: TaskContext) -> ModelRouteDecision:
        """Route task context across local Ollama and configured cloud providers."""
        task_kind = infer_task_kind(context)
        has_ollama = is_provider_configured("ollama", self._settings)
        cloud_configured = self._configured_cloud_chain(task_kind)
        cloud_healthy = self._healthy_only(cloud_configured)
        ollama_healthy = has_ollama and self._health.is_available("ollama")

        privacy_local = (
            (self._settings.jarvis_llm_privacy_preference or "any").strip().lower() == "local"
        )
        if privacy_local:
            return self._build_decision(
                RouteTier.LOCAL_FAST,
                task_kind=task_kind,
                reason=f"Privacy preference set to local; using Ollama for task={task_kind.value}",
                primary="ollama",
                fallbacks=[],
            )

        # 1. Explicit tier override
        if context.force_tier == RouteTier.CLOUD_DEEP:
            if cloud_healthy:
                return self._build_decision(
                    RouteTier.CLOUD_DEEP,
                    task_kind=task_kind,
                    reason=f"Forced CLOUD_DEEP override for task={task_kind.value}",
                    primary=cloud_healthy[0],
                    fallbacks=[*cloud_healthy[1:], *(["ollama"] if has_ollama else [])],
                )
            if cloud_configured and not ollama_healthy:
                return self._build_decision(
                    RouteTier.CLOUD_DEEP,
                    task_kind=task_kind,
                    reason=f"Forced CLOUD_DEEP (retrying cooled-down {cloud_configured[0]})",
                    primary=cloud_configured[0],
                    fallbacks=[*cloud_configured[1:], *(["ollama"] if has_ollama else [])],
                )
            return self._build_decision(
                RouteTier.LOCAL_FAST,
                task_kind=task_kind,
                reason=(
                    "Forced CLOUD_DEEP but no healthy cloud provider available; using local Ollama"
                ),
                primary="ollama",
                fallbacks=cloud_configured,
            )

        if context.force_tier == RouteTier.LOCAL_FAST:
            return self._build_decision(
                RouteTier.LOCAL_FAST,
                task_kind=task_kind,
                reason=f"Forced LOCAL_FAST override for task={task_kind.value}",
                primary="ollama",
                fallbacks=cloud_healthy,
            )

        # 2. Only Ollama or only cloud configured
        if cloud_configured and not has_ollama:
            ordered = cloud_healthy or cloud_configured
            return self._build_decision(
                RouteTier.CLOUD_DEEP,
                task_kind=task_kind,
                reason=f"Ollama unavailable; routing task={task_kind.value} to {ordered[0]}",
                primary=ordered[0],
                fallbacks=ordered[1:],
            )

        if has_ollama and not cloud_configured:
            return self._build_decision(
                RouteTier.LOCAL_FAST,
                task_kind=task_kind,
                reason=(
                    f"No cloud API keys configured; using local Ollama for task={task_kind.value}"
                ),
                primary="ollama",
                fallbacks=[],
            )

        if not has_ollama and not cloud_configured:
            return self._build_decision(
                RouteTier.LOCAL_FAST,
                task_kind=task_kind,
                reason="Defaulting to local Ollama (no providers explicitly configured)",
                primary="ollama",
                fallbacks=[],
            )

        # 3. Escalate to CLOUD_DEEP only when measurable signals warrant it & cloud is healthy
        escalation_reason = self._cloud_escalation_reason(context, task_kind)
        if escalation_reason is not None:
            if cloud_healthy:
                return self._build_decision(
                    RouteTier.CLOUD_DEEP,
                    task_kind=task_kind,
                    reason=escalation_reason,
                    primary=cloud_healthy[0],
                    fallbacks=[*cloud_healthy[1:], *(["ollama"] if ollama_healthy else [])],
                )
            # Cloud providers are configured but cooling down (e.g. OpenRouter 402):
            # avoid wasting latency on a known-failing endpoint and stay local.
            cooled = ", ".join(cloud_configured)
            return self._build_decision(
                RouteTier.LOCAL_FAST,
                task_kind=task_kind,
                reason=(
                    f"Cloud providers cooling down ({cooled}); "
                    f"keeping task={task_kind.value} on local Ollama"
                ),
                primary="ollama",
                fallbacks=[],
            )

        # 4. Everyday single-step/medium tasks stay on local Ollama (fast, free, private)
        return self._build_decision(
            RouteTier.LOCAL_FAST,
            task_kind=task_kind,
            reason=f"Standard task={task_kind.value} routed to local Ollama for low latency",
            primary="ollama",
            fallbacks=cloud_healthy,
        )

    @staticmethod
    def _cloud_escalation_reason(context: TaskContext, task_kind: TaskKind) -> str | None:
        if (context.recovery_count or 0) > 0 or context.last_error:
            return (
                f"Recovery reasoning required (attempt {context.recovery_count or 0}): "
                f"{context.last_error or 'previous failure'}"
            )
        if context.requires_deep_reasoning:
            return "Task marked as requiring deep multi-step planning"
        goal_text = (context.user_goal or "").strip()
        if any(conj in goal_text.lower() for conj in _COMPOUND_MARKERS) or len(goal_text) > 160:
            return "Compound or multi-clause user goal requires deep decomposition"
        if len(context.conversation_history or []) > 8:
            return (
                f"Long dialogue context ({len(context.conversation_history or [])} turns) "
                "requires higher capacity"
            )
        if (context.step_count or 0) > 3:
            return (
                f"Multi-step execution ({context.step_count} steps) "
                "transitioning to deep reasoning"
            )
        if (
            context.is_ambiguous
            and context.laya_decision
            and not context.laya_decision.is_confident
        ):
            return (
                f"Ambiguity with low Laya confidence ({context.laya_decision.confidence:.2f}) "
                "requires cloud reasoning"
            )
        # Note: coding and vision default to local specialized models (qwen2.5-coder:3b /
        # minicpm-v4.6:latest) unless deep reasoning/recovery/compound signals fire,
        # matching user preference for local-first autonomy with optional cloud keys.
        _ = task_kind
        return None

    def _model_for(self, provider: str, task_kind: TaskKind) -> str:
        if provider == "ollama":
            return self._ollama_model(task_kind)
        return model_for_provider(provider, self._settings)

    def _build_decision(
        self,
        tier: RouteTier,
        *,
        task_kind: TaskKind,
        reason: str,
        primary: str,
        fallbacks: list[str],
    ) -> ModelRouteDecision:
        deduped: list[tuple[str, str]] = []
        seen = {primary}
        for name in fallbacks:
            if not name or name in seen:
                continue
            seen.add(name)
            deduped.append((name, self._model_for(name, task_kind)))

        fb_provider = deduped[0][0] if deduped else None
        fb_model = deduped[0][1] if deduped else None
        return ModelRouteDecision(
            tier=tier,
            provider=primary,
            model=self._model_for(primary, task_kind),
            reason=reason,
            fallback_provider=fb_provider,
            fallback_model=fb_model,
            task_kind=task_kind.value,
            fallback_chain=tuple(deduped),
        )

    def _build_client(self, provider: str, model: str | None = None) -> Any:
        if provider == "ollama" and model:
            from app.llm.ollama import OllamaClient

            return OllamaClient(self._settings, model_override=model)
        return build_provider_client(provider, self._settings)

    def get_client(self, decision: ModelRouteDecision) -> Any:
        """Instantiate the active provider client for this decision."""
        return self._build_client(decision.provider, decision.model)

    def get_fallback_client(self, decision: ModelRouteDecision) -> Any | None:
        """Instantiate first fallback provider client if primary fails."""
        if not decision.fallback_provider:
            return None
        try:
            return self._build_client(decision.fallback_provider, decision.fallback_model)
        except Exception as exc:
            logger.warning(
                "Could not build fallback client for %s: %s",
                decision.fallback_provider,
                exc,
            )
            return None

    def get_fallback_clients(self, decision: ModelRouteDecision) -> list[tuple[str, str, Any]]:
        """Instantiate all fallback clients in priority order."""
        chain = decision.fallback_chain or (
            ((decision.fallback_provider, decision.fallback_model or ""),)
            if decision.fallback_provider
            else ()
        )
        clients: list[tuple[str, str, Any]] = []
        for provider, model in chain:
            try:
                clients.append((provider, model, self._build_client(provider, model or None)))
            except Exception as exc:
                logger.warning("Could not build fallback client for %s: %s", provider, exc)
        return clients


default_main_llm_router = MainLLMRouter()

__all__ = [
    "MainLLMRouter",
    "ModelRouteDecision",
    "RouteTier",
    "TaskContext",
    "TaskKind",
    "default_main_llm_router",
    "infer_task_kind",
]
