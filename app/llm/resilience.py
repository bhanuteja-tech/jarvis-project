"""LLM provider retry/backoff engine.

Conservative retry logic for transient failures (timeouts, rate limits, server errors).
Never retries authentication failures, invalid model errors, or malformed responses.
Exponential backoff with full jitter; hard ceiling on max attempts.
"""

from __future__ import annotations

import asyncio
import logging
import random
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

from app.llm.base import (
    AuthenticationFailedError,
    InvalidModelError,
    LLMProviderError,
    LLMTimeoutError,
    ProviderHTTPError,
    ProviderUnavailableError,
    RateLimitedError,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")


def full_jitter(delay: float) -> float:
    """AWS-style full jitter: uniform random sample over [0, delay]."""
    return random.uniform(0.0, delay)


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3  # includes the first attempt
    initial_backoff_seconds: float = 0.5
    max_backoff_seconds: float = 10.0
    backoff_multiplier: float = 2.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.initial_backoff_seconds < 0:
            raise ValueError("initial_backoff_seconds must be >= 0")
        if self.max_backoff_seconds < self.initial_backoff_seconds:
            raise ValueError("max_backoff_seconds must be >= initial_backoff_seconds")
        if self.backoff_multiplier <= 1:
            raise ValueError("backoff_multiplier must be > 1")


def _backoff_delay(policy: RetryPolicy, attempt: int) -> float:
    raw = policy.initial_backoff_seconds * (policy.backoff_multiplier ** (attempt - 1))
    return min(raw, policy.max_backoff_seconds)


def _is_retryable_error(error: LLMProviderError) -> bool:
    """Determine if an error is retryable."""
    # Retry timeouts, rate limits, and server errors
    if isinstance(error, (LLMTimeoutError, RateLimitedError)):
        return True
    if isinstance(error, ProviderHTTPError):
        # ProviderHTTPError with 5xx status codes are retryable; 4xx errors are not.
        status = getattr(error, "status_code", None)
        if status is not None:
            return 500 <= status <= 599
        err_msg = str(error).lower()
        if any(f"({code})" in err_msg for code in range(400, 500)):
            return False
        return True
    # Never retry auth failures, invalid model, or malformed responses
    return False


async def execute_with_retry(
    operation: Callable[[], Awaitable[T]],
    *,
    policy: RetryPolicy,
    context: Mapping[str, Any] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    jitter_rng: Callable[[float], float] = full_jitter,
) -> T:
    """Run `operation()` honoring `policy`.

    `sleep` and `jitter_rng` are injectable so tests can make timing fully
    deterministic and fast. `context` is attached to retry log records.
    """
    ctx = dict(context or {})
    attempt = 0

    while True:
        attempt += 1
        try:
            return await operation()
        except LLMProviderError as exc:
            if not _is_retryable_error(exc) or attempt >= policy.max_attempts:
                logger.error(
                    "LLM provider call failed (non-retryable or max attempts reached)",
                    extra={
                        **ctx,
                        "attempt": attempt,
                        "max_attempts": policy.max_attempts,
                        "error_kind": type(exc).__name__,
                        "error_code": exc.code,
                    },
                )
                raise

            delay = jitter_rng(_backoff_delay(policy, attempt))
            logger.warning(
                "LLM provider call failed; scheduling retry (backoff=%0.3fs)",
                delay,
                extra={
                    **ctx,
                    "attempt": attempt,
                    "next_delay_seconds": round(delay, 3),
                    "error_kind": type(exc).__name__,
                    "error_code": exc.code,
                },
            )
            await sleep(delay)


# Cooldown windows for unhealthy providers so callers stop wasting latency on
# exhausted quotas (402), bad keys (401/403), missing models (404), or outages.
AUTH_OR_QUOTA_COOLDOWN_SECONDS = 3600.0
TRANSIENT_COOLDOWN_SECONDS = 30.0


def classify_failure_cooldown(error: BaseException | int | None) -> tuple[float, str]:
    """Return ``(cooldown_seconds, reason)`` for a provider error or HTTP status."""
    status: int | None = error if isinstance(error, int) else getattr(error, "status_code", None)
    text = str(error or "").lower()

    if (
        status == 402
        or "402" in text
        or "payment required" in text
        or "insufficient credit" in text
    ):
        return AUTH_OR_QUOTA_COOLDOWN_SECONDS, "payment_required"
    if isinstance(error, AuthenticationFailedError) or status in (401, 403):
        return AUTH_OR_QUOTA_COOLDOWN_SECONDS, "auth_failed"
    if isinstance(error, InvalidModelError) or status == 404:
        return AUTH_OR_QUOTA_COOLDOWN_SECONDS, "invalid_model"
    if isinstance(error, RateLimitedError) or status == 429:
        return TRANSIENT_COOLDOWN_SECONDS, "rate_limited"
    if isinstance(error, (LLMTimeoutError, ProviderUnavailableError)):
        return TRANSIENT_COOLDOWN_SECONDS, "unavailable_or_timeout"
    if isinstance(error, ProviderHTTPError) and status is not None and 500 <= status <= 599:
        return TRANSIENT_COOLDOWN_SECONDS, f"http_{status}"
    return TRANSIENT_COOLDOWN_SECONDS, "provider_error"


class ProviderHealthTracker:
    """Thread-safe in-memory cooldown tracker keyed by provider name."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._states: dict[str, tuple[float, str]] = {}  # provider -> (retry_after_ts, reason)

    def record_failure(
        self,
        provider: str,
        error: BaseException | int | None = None,
        *,
        cooldown_seconds: float | None = None,
    ) -> float:
        key = (provider or "").strip().lower()
        if not key:
            return 0.0
        default_cd, reason = classify_failure_cooldown(error)
        cd = max(0.0, float(default_cd if cooldown_seconds is None else cooldown_seconds))
        retry_at = self._clock() + cd
        with self._lock:
            self._states[key] = (retry_at, reason)
        logger.info(
            "Provider %s placed on %.0fs cooldown (reason=%s)",
            key,
            cd,
            reason,
        )
        return cd

    def record_success(self, provider: str) -> None:
        key = (provider or "").strip().lower()
        if not key:
            return
        with self._lock:
            self._states.pop(key, None)

    def cooldown_remaining(self, provider: str) -> float:
        key = (provider or "").strip().lower()
        if not key:
            return 0.0
        now = self._clock()
        with self._lock:
            entry = self._states.get(key)
            if entry is None:
                return 0.0
            retry_at, _reason = entry
            remaining = retry_at - now
            if remaining <= 0:
                self._states.pop(key, None)
                return 0.0
            return remaining

    def is_available(self, provider: str) -> bool:
        return self.cooldown_remaining(provider) <= 0.0

    def reset(self) -> None:
        with self._lock:
            self._states.clear()

    def snapshot(self) -> dict[str, dict[str, Any]]:
        now = self._clock()
        out: dict[str, dict[str, Any]] = {}
        with self._lock:
            for key, (retry_at, reason) in list(self._states.items()):
                remaining = retry_at - now
                if remaining <= 0:
                    self._states.pop(key, None)
                    continue
                out[key] = {
                    "available": False,
                    "cooldown_remaining_seconds": round(remaining, 1),
                    "reason": reason,
                }
        return out


default_provider_health = ProviderHealthTracker()


__all__ = [
    "AUTH_OR_QUOTA_COOLDOWN_SECONDS",
    "TRANSIENT_COOLDOWN_SECONDS",
    "ProviderHealthTracker",
    "RetryPolicy",
    "classify_failure_cooldown",
    "default_provider_health",
    "execute_with_retry",
    "full_jitter",
]
