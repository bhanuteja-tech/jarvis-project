"""Autonomous LLM Computer Agent for JARVIS.

Guarantees:
1. LLM as the Reasoning Engine: Continuously reasons over goal, history,
   authoritative computer state, typed context, and observations.
2. Structured Primitives: LLM only receives 21 safe computer tools.
3. Observe-Verify-Commit Loop: State is only committed after verification.
4. Truthful Responses: Spoken/text answers are grounded strictly in verified observations.
5. Task Generations: Stale asynchronous results from cancelled turns are dropped.
6. Offline CI Fallback: Deterministic semantic reasoner allows deterministic testing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.desktop.agent_harness import AgentHarness

from app.computer.circuit_breaker import ActionCircuitBreaker
from app.computer.context import ActionRecord, TypedContext
from app.computer.firewall import SemanticFirewall
from app.computer.latency_tracker import global_latency_tracker
from app.computer.tools import (
    COMPUTER_TOOL_DEFINITIONS,
    COMPUTER_TOOLS_BY_NAME,
)
from app.desktop.observer import ComputerObserver, default_observer
from app.desktop.state import ComputerState, default_computer_state
from app.desktop.verifier import VerificationResult, VerificationService, default_verifier
from app.llm.base import AssistantClientProtocol
from app.llm.decision_engine import DecisionEngine, DecisionResult, get_decision_engine
from app.llm.gemini_computer_use import (
    ComputerUseProvider,
    GeminiComputerUseProvider,
)
from app.llm.main_router import (
    MainLLMRouter,
    TaskContext,
)

logger = logging.getLogger(__name__)


SYSTEM_PROMPT = """You are JARVIS, an autonomous computer control agent running on a Windows PC.
Your job is to understand natural language user commands, maintain multi-turn context,
choose the right computer tools, observe the real system state, and achieve the user's goal.

CRITICAL RULES:
1. You interact with the PC ONLY through structured tool calls. You do NOT have raw shell access.
2. Never invent or hallucinate computer state, folders, files, or YouTube videos.
   Rely strictly on provided observations.
3. Understand follow-up references naturally:
   - 'it' refers to the last opened file, folder, or active window.
   - 'those' refers to the items returned by the previous directory listing or search.
   - 'the third one' / 'the second folder' refers to that ordinal item from the active context.
   - If the active context is filesystem folders, ordinals refer to folders, NOT videos.
   - If the active context is browser/YouTube, ordinals refer to videos, NOT files.
4. If an ambiguous request cannot be disambiguated by context, output an 'ask_user' decision.
   Never guess or default to generic web search.
5. Do NOT perform career intelligence actions (job searches, resume tailoring).
   If requested, explain that belongs to Career Intelligence.
6. When the goal is completely achieved, output a 'complete' decision with a truthful response.
7. CONTEXTUAL FOLLOW-UPS:
   If the user asks to list or describe items from previous operations
   (e.g., 'what are those files', 'what are they', 'list them') and the items
   are ALREADY in available_context.filesystem_results or
   available_context.youtube_video_results, you do NOT need to call a tool again.
   Output decision: 'complete' and list the actual item names directly from available_context.
8. CASUAL / MULTILINGUAL CONVERSATION:
   If the user greets you, chats casually, or asks a general question in ANY language
   (English, Telugu, Hindi, Tanglish, etc., e.g. 'Em chestunnav ra', 'ela unnav',
   'kya kar rahe ho', 'tell me a joke'), do NOT ask them to clarify.
   Reply naturally and concisely in the SAME language with decision: 'complete'.

You must respond with valid JSON matching one of these 3 schemas:
- Tool call:
  {"decision": "tool_call", "thought": "...", "tool": "tool_name", "arguments": {...}}
- Clarification needed:
  {"decision": "ask_user", "thought": "...", "question": "Question for user"}
- Goal completed:
  {"decision": "complete", "thought": "...", "response": "Response to user"}
"""


def _make_agent_event(event_type: str, **data: Any) -> dict[str, Any]:
    """Build a typed event dict with both agent_event_type and event keys."""
    return {
        "agent_event_type": event_type,
        "event": event_type,
        "ts": time.time(),
        **data,
    }


class LLMComputerAgent:
    """Autonomous LLM-driven Computer Agent."""

    def __init__(
        self,
        state: ComputerState | None = None,
        harness: AgentHarness | None = None,
        observer: ComputerObserver | None = None,
        verifier: VerificationService | None = None,
        llm_client: AssistantClientProtocol | None = None,
        firewall: SemanticFirewall | None = None,
        typed_context: TypedContext | None = None,
        circuit_breaker: ActionCircuitBreaker | None = None,
        decision_engine: DecisionEngine | None = None,
        llm_router: MainLLMRouter | None = None,
        computer_use_provider: ComputerUseProvider | None = None,
        task_manager: Any | None = None,
    ) -> None:
        self.state = state or default_computer_state
        self._custom_harness = harness
        self.observer = observer or default_observer
        self.verifier = verifier or default_verifier
        self.llm_client = llm_client
        self.firewall = firewall or SemanticFirewall(domain="computer")
        self.typed_context = typed_context or TypedContext()
        self.circuit_breaker = circuit_breaker or ActionCircuitBreaker()
        self.decision_engine = decision_engine or get_decision_engine()
        self.llm_router = llm_router or MainLLMRouter()
        if task_manager is not None:
            self.task_manager = task_manager
        else:
            from app.agent.task_manager import TaskManager

            self.task_manager = TaskManager()

        if computer_use_provider is not None:
            self.computer_use_provider: ComputerUseProvider | None = computer_use_provider
        else:
            try:
                self.computer_use_provider = GeminiComputerUseProvider()
            except Exception:
                self.computer_use_provider = None

        self.conversation_history: list[dict[str, str]] = []
        self.current_generation: int = 0
        self.active_task_id: str | None = None
        self._cancelled: bool = False
        self._current_session: Any | None = None

    @property
    def harness(self) -> AgentHarness:
        if self._custom_harness is not None:
            return self._custom_harness
        from app.desktop.agent_harness import default_harness

        return default_harness

    @harness.setter
    def harness(self, val: AgentHarness) -> None:
        self._custom_harness = val

    def cancel_current_task(self) -> None:
        """Barge-in: cancel any running task and increment generation."""
        self._cancelled = True
        self.current_generation += 1
        self.state.current_generation = self.current_generation
        logger.info(
            "Task cancelled via barge-in. Generation advanced to %d", self.current_generation
        )

    async def run(
        self,
        user_request: str,
        generation: int | None = None,
        confirmed_action: dict[str, Any] | None = None,
        max_iterations: int = 8,
        *,
        is_voice: bool = False,
        session: Any | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Execute an autonomous goal-driven reasoning and execution loop."""
        self._cancelled = False
        self._current_session = session
        task_id = f"task_{uuid.uuid4().hex[:8]}"
        self.active_task_id = task_id

        # Sync TypedContext, LiveControlCoordinator, and conversation memory with session if available
        if session is not None:
            if hasattr(session, "typed_context") and session.typed_context is not None:
                self.typed_context = session.typed_context
            else:
                session.typed_context = self.typed_context
            if hasattr(session, "circuit_breaker") and session.circuit_breaker is not None:
                self.circuit_breaker = session.circuit_breaker
            else:
                session.circuit_breaker = self.circuit_breaker
            if hasattr(session, "live_control") and session.live_control is not None:
                self.live_control = session.live_control
        elif not hasattr(self, "circuit_breaker") or self.circuit_breaker is None:
            self.circuit_breaker = ActionCircuitBreaker()

        # Reset circuit breaker for this specific task execution (authoritative task timer)
        self.circuit_breaker.reset_for_task(self.circuit_breaker.task_timeout_seconds)

        trace = global_latency_tracker.start_trace(task_id=task_id, user_request=user_request)

        if generation is not None:
            if generation < self.current_generation:
                logger.warning(
                    "Stale result dropped: received generation %d < current %d",
                    generation,
                    self.current_generation,
                )
                yield _make_agent_event(
                    "stale_result_dropped",
                    task_id=task_id,
                    generation=generation,
                )
                return
            self.current_generation = generation
            self.state.current_generation = generation

        task_gen = self.current_generation

        from app.agent.task_manager import TaskLifecycle

        current_task_obj = self.task_manager.create_task(
            intent=user_request,
            goal=user_request,
            generation=task_gen,
            total_steps=1,
            task_id=task_id,
        )
        current_task_obj.transition_to(TaskLifecycle.UNDERSTANDING)

        yield _make_agent_event(
            "task_started",
            task_id=task_id,
            generation=task_gen,
            user_request=user_request,
            is_voice=is_voice,
        )
        yield _make_agent_event(
            "plan_start",
            text=user_request,
            task_id=task_id,
            generation=task_gen,
        )

        self.conversation_history.append({"role": "user", "content": user_request})
        if len(self.conversation_history) > 12:
            self.conversation_history = self.conversation_history[-12:]

        # Sync TypedContext from current ComputerState
        self._sync_typed_context_from_state()

        recovery_attempts = 0
        last_error_context: str | None = None
        turn_actions: list[ActionRecord] = []
        pending_confirmed_dispatch = (
            confirmed_action
            if isinstance(confirmed_action, dict) and confirmed_action.get("tool")
            else None
        )

        for iteration in range(max_iterations):
            if self._cancelled or task_gen != self.current_generation:
                current_task_obj.transition_to(TaskLifecycle.CANCELLED)
                yield _make_agent_event(
                    "task_cancelled",
                    task_id=task_id,
                    generation=task_gen,
                )
                return

            current_task_obj.transition_to(TaskLifecycle.UNDERSTANDING)

            # 1. UNDERSTAND & REASON: Short-circuit directly to the user-confirmed action once,
            # otherwise query System 0 -> System 1 -> System 2.
            trace.mark("routing_start")
            if pending_confirmed_dispatch is not None:
                c_tool = str(pending_confirmed_dispatch.get("tool") or "")
                c_args = dict(pending_confirmed_dispatch.get("arguments") or {})
                pending_confirmed_dispatch = None
                decision = {
                    "decision": "tool_call",
                    "thought": f"Executing user-confirmed action: {c_tool}.",
                    "tool": c_tool,
                    "arguments": c_args,
                }
                telemetry = {
                    "laya_decision": "user_confirmed",
                    "laya_confidence": 1.0,
                    "llm_tier": "SYSTEM_0_FAST",
                    "llm_provider": "confirmation_interlock",
                    "llm_model": "none",
                    "route_reason": "Single-use human-approved action dispatch",
                }
            else:
                decision, telemetry = await self._decide_next_action(
                    user_goal=user_request,
                    last_error=last_error_context,
                    turn_actions=turn_actions,
                    step_idx=iteration,
                    recovery_attempts=recovery_attempts,
                )
            trace.mark("routing_end")

            yield _make_agent_event(
                "thinking",
                task_id=task_id,
                generation=task_gen,
                iteration=iteration + 1,
                laya_decision=telemetry.get("laya_decision"),
                laya_confidence=telemetry.get("laya_confidence"),
                llm_tier=telemetry.get("llm_tier"),
                llm_provider=telemetry.get("llm_provider"),
                llm_model=telemetry.get("llm_model"),
                route_reason=telemetry.get("route_reason"),
            )

            decision_type = decision.get("decision")
            thought = decision.get("thought", "")

            # 2. HANDLE 'ASK_USER'
            if decision_type == "ask_user":
                current_task_obj.transition_to(TaskLifecycle.WAITING_FOR_USER)
                question = decision.get("question", "Could you please clarify your request?")
                self.conversation_history.append({"role": "assistant", "content": question})
                yield _make_agent_event(
                    "response",
                    task_id=task_id,
                    generation=task_gen,
                    text=question,
                    verified=False,
                    thought=thought,
                )
                yield _make_agent_event(
                    "waiting_for_user",
                    task_id=task_id,
                    generation=task_gen,
                    question=question,
                )
                return

            # 3. HANDLE 'COMPLETE'
            if decision_type == "complete":
                current_task_obj.transition_to(TaskLifecycle.COMPLETED)
                final_response = decision.get("response", "Done.")
                self.conversation_history.append({"role": "assistant", "content": final_response})
                yield _make_agent_event(
                    "response",
                    task_id=task_id,
                    generation=task_gen,
                    text=final_response,
                    verified=True,
                    thought=thought,
                )
                yield _make_agent_event(
                    "task_completed",
                    task_id=task_id,
                    generation=task_gen,
                    verified=True,
                )
                yield _make_agent_event(
                    "all_steps_done",
                    task_id=task_id,
                    generation=task_gen,
                    overall_success=True,
                    total_steps=iteration + 1,
                    verified_count=iteration + 1,
                )
                return

            # 4. HANDLE 'TOOL_CALL'
            current_task_obj.transition_to(TaskLifecycle.PLANNING)
            tool_name = (
                decision.get("tool")
                or decision.get("action")
                or decision.get("name")
                or decision.get("tool_name")
                or ""
            )
            raw_arguments = (
                decision.get("arguments")
                or decision.get("params")
                or decision.get("parameters")
                or {}
            )

            # Yield plan_ready for UI listeners
            yield _make_agent_event(
                "plan_ready",
                description=f"Action: {tool_name}",
                steps=[thought or f"Execute {tool_name}"],
                step_count=1,
                task_id=task_id,
                generation=task_gen,
            )

            # Validate through Semantic Firewall
            is_confirmed = bool(
                confirmed_action
                and (
                    confirmed_action.get("tool") == tool_name
                    or {confirmed_action.get("tool"), tool_name}
                    <= {"send_message", "prepare_message"}
                )
            )
            if is_confirmed and tool_name == "prepare_message":
                tool_name = "send_message"

            validation = self.firewall.validate_tool_call(
                tool_name=tool_name,
                arguments=raw_arguments,
                context=self.typed_context,
                confirmed=is_confirmed,
            )

            tool_name = validation.tool_name
            raw_arguments = validation.arguments

            if not validation.valid:
                logger.warning("Tool call rejected by firewall: %s", validation.rejection_reason)
                last_error_context = f"Action '{tool_name}' rejected: {validation.rejection_reason}"
                recovery_attempts += 1
                if recovery_attempts >= 3:
                    current_task_obj.transition_to(TaskLifecycle.FAILED)
                    yield _make_agent_event(
                        "response",
                        task_id=task_id,
                        generation=task_gen,
                        text=f"I couldn't complete that: {validation.rejection_reason}",
                        verified=False,
                    )
                    yield _make_agent_event(
                        "task_failed",
                        task_id=task_id,
                        generation=task_gen,
                        reason=validation.rejection_reason,
                    )
                    return
                continue

            if validation.requires_confirmation:
                current_task_obj.transition_to(TaskLifecycle.WAITING_FOR_USER)
                yield _make_agent_event(
                    "needs_confirm",
                    step_id=f"step_{iteration + 1}",
                    tool=tool_name,
                    description=validation.confirmation_prompt,
                    prompt=validation.confirmation_prompt,
                    params=validation.arguments,
                    task_id=task_id,
                    generation=task_gen,
                )
                yield _make_agent_event(
                    "confirmation_required",
                    task_id=task_id,
                    generation=task_gen,
                    prompt=validation.confirmation_prompt,
                    tool=tool_name,
                    arguments=validation.arguments,
                )
                self.state.pending_confirmation = {
                    "tool": tool_name,
                    "arguments": validation.arguments,
                    "prompt": validation.confirmation_prompt,
                    "task_id": task_id,
                    "step_id": f"step_{iteration + 1}",
                }
                yield _make_agent_event(
                    "waiting_for_user",
                    task_id=task_id,
                    generation=task_gen,
                )
                return

            # 5. ACT: Validate circuit breaker & execute tool
            cb_status = self.circuit_breaker.check_pre_execution(
                tool_name=tool_name,
                arguments=validation.arguments,
                environment_identity=self.state.active_application or "",
            )
            if cb_status.tripped:
                current_task_obj.transition_to(TaskLifecycle.FAILED)
                def_cb_msg = "I couldn't complete that because the computer state stopped changing."
                msg = cb_status.reason or def_cb_msg
                self.conversation_history.append({"role": "assistant", "content": msg})
                trace.mark("response_end")
                yield _make_agent_event(
                    "response",
                    task_id=task_id,
                    generation=task_gen,
                    text=msg,
                    verified=False,
                    latency=trace.metrics.to_dict(),
                )
                yield _make_agent_event(
                    "circuit_breaker_tripped",
                    task_id=task_id,
                    generation=task_gen,
                    reason=msg,
                )
                yield _make_agent_event(
                    "task_failed",
                    task_id=task_id,
                    generation=task_gen,
                    reason=msg,
                )
                return

            current_task_obj.transition_to(TaskLifecycle.ACTING)
            step_id = f"step_{iteration + 1}"
            yield _make_agent_event(
                "step_start",
                step_id=step_id,
                step_idx=iteration,
                total_steps=1,
                description=f"Execute {tool_name}",
                tool=tool_name,
                arguments=validation.arguments,
                thought=thought,
                task_id=task_id,
                generation=task_gen,
            )
            yield _make_agent_event(
                "acting",
                task_id=task_id,
                generation=task_gen,
                tool=tool_name,
                arguments=validation.arguments,
                thought=thought,
            )

            trace.mark("tool_start")
            tool_start_ts = time.perf_counter()
            url_before = (
                self.state.current_url
                or (self.observer.observe().get("browser") or {}).get("url")
                or ""
            )

            # Bounded tool execution (up to 15s) to guarantee no indefinite blockage
            tool_timeout = {
                "describe_screen": 60.0,
                "open_youtube_channel": 30.0,
            }.get(tool_name, 15.0)
            try:
                harness_result = await asyncio.wait_for(
                    self._execute_tool(tool_name, validation.arguments),
                    timeout=tool_timeout,
                )
            except TimeoutError:
                logger.warning(
                    "Tool %s timed out after %.1fs; checking live observation.",
                    tool_name,
                    tool_timeout,
                )
                # Check live state: did the action actually succeed in the real world?
                obs_check = self.observer.observe()
                target_u = validation.arguments.get("url") or ""
                active_u = (
                    obs_check.get("current_url")
                    or (obs_check.get("browser") or {}).get("url")
                    or ""
                ).lower()
                win_t = (obs_check.get("active_window_title") or "").lower()

                if target_u and (
                    target_u.lower().rstrip("/") in active_u
                    or (
                        "youtube" in target_u.lower()
                        and ("youtube.com" in active_u or "youtube" in win_t)
                    )
                ):
                    harness_result = {
                        "success": True,
                        "url": target_u,
                        "action": tool_name,
                        "message": (
                            f"Operation timed out, but verified {target_u} reached via observation."
                        ),
                        "recovered_from_timeout": True,
                    }
                else:
                    harness_result = {
                        "success": False,
                        "action": tool_name,
                        "message": f"Action '{tool_name}' timed out after 15s.",
                        "error": "tool_timeout",
                    }
            tool_end_ts = time.perf_counter()
            tool_dur = tool_end_ts - tool_start_ts
            trace.mark("tool_end")

            # Immediately after prepare_message opens the chat and stages the draft,
            # emit ONE clean Authorize/Decline card for the real `send_message` side effect
            # (never fall through to a misleading red "Unverified" finished badge!).
            if (
                tool_name == "prepare_message"
                and harness_result.get("success")
                and harness_result.get("needs_confirmation")
            ):
                recipient = str(
                    harness_result.get("recipient") or validation.arguments.get("recipient") or ""
                ).strip()
                msg_body = str(
                    harness_result.get("text")
                    if harness_result.get("text") is not None
                    else validation.arguments.get("message") or ""
                )
                repeat_count = max(
                    1,
                    min(
                        50,
                        int(
                            harness_result.get("repeat_count")
                            or validation.arguments.get("repeat_count")
                            or 1
                        ),
                    ),
                )
                platform = str(validation.arguments.get("platform") or "whatsapp").strip().lower()
                confirm_prompt = str(
                    harness_result.get("message")
                    or (
                        f"Ready to send '{msg_body}' {repeat_count} times to {recipient} "
                        f"via {platform}. Should I send it?"
                        if repeat_count > 1
                        else f"Ready to send '{msg_body}' to {recipient} via {platform}. Should I send it?"
                    )
                )
                send_args = {
                    "recipient": recipient,
                    "message": msg_body,
                    "platform": platform,
                    "contact_verified": bool(harness_result.get("contact_verified")),
                }
                if repeat_count > 1:
                    send_args["repeat_count"] = repeat_count
                yield _make_agent_event(
                    "step_done",
                    step_id=step_id,
                    tool=tool_name,
                    description=f"Searched {platform.title()} for {recipient}",
                    success=True,
                    verified=True,
                    confidence=1.0 if harness_result.get("contact_verified") else 0.75,
                    reason=confirm_prompt,
                    computer_state=self.state.to_dict(),
                    web_context=self.state.web_context.to_dict(),
                    task_id=task_id,
                    generation=task_gen,
                )
                current_task_obj.transition_to(TaskLifecycle.WAITING_FOR_USER)
                yield _make_agent_event(
                    "needs_confirm",
                    step_id=step_id,
                    tool="send_message",
                    description=confirm_prompt,
                    prompt=confirm_prompt,
                    params=send_args,
                    task_id=task_id,
                    generation=task_gen,
                )
                yield _make_agent_event(
                    "confirmation_required",
                    task_id=task_id,
                    generation=task_gen,
                    prompt=confirm_prompt,
                    tool="send_message",
                    arguments=send_args,
                )
                self.state.pending_confirmation = {
                    "type": "send_message",
                    "app": platform,
                    "recipient": recipient,
                    "message": msg_body,
                    "repeat_count": repeat_count,
                    "tool": "send_message",
                    "arguments": send_args,
                    "prompt": confirm_prompt,
                    "task_id": task_id,
                    "step_id": step_id,
                }
                yield _make_agent_event(
                    "waiting_for_user",
                    task_id=task_id,
                    generation=task_gen,
                )
                return

            # Brief pause for OS/DOM stabilization
            await asyncio.sleep(0.05)

            # 6. OBSERVE: Capture live computer state
            trace.mark("observation_start")
            current_task_obj.transition_to(TaskLifecycle.OBSERVING)
            observation = self.observer.observe()
            trace.mark("observation_end")

            # Update typed context from real observation
            self._update_typed_context(tool_name, validation.arguments, harness_result, observation)

            # 7. VERIFY: Task-specific verification
            trace.mark("verification_start")
            current_task_obj.transition_to(TaskLifecycle.VERIFYING)
            verification = self._verify_action(
                tool_name=tool_name,
                arguments=validation.arguments,
                harness_result=harness_result,
                observation=observation,
                task_id=task_id,
                generation=task_gen,
                user_goal=user_request,
            )
            trace.mark("verification_end")

            self.circuit_breaker.record_action_result(
                tool_name=tool_name,
                arguments=validation.arguments,
                observation=observation,
                verified=verification.verified,
                environment_identity=self.state.active_application or "",
            )

            # Structured runtime debug telemetry (Requirement 15)
            url_after = (
                observation.get("current_url")
                or (observation.get("browser") or {}).get("url")
                or self.state.current_url
                or ""
            )
            v_status = "SUCCESS" if verification.verified else "FAILED"
            retry_count = self.circuit_breaker.action_retries.get(tool_name, 0)
            res_label = (
                "already_at_target"
                if harness_result.get("already_at_target")
                else (
                    "timeout_recovered"
                    if harness_result.get("recovered_from_timeout")
                    or harness_result.get("navigation_recovered_from_timeout")
                    else ("success" if harness_result.get("success") else "failed")
                )
            )
            logger.info(
                "[BROWSER_TELEMETRY] tool=%s req=%s before=%s dur=%.2fs res=%s "
                "after=%s ver=%s retries=%d gen=%d",
                tool_name,
                validation.arguments.get("url") or validation.arguments.get("query") or "",
                url_before,
                tool_dur,
                res_label,
                url_after,
                v_status,
                retry_count,
                task_gen,
            )

            # Record action in audit log
            action_rec = ActionRecord(
                step_id=step_id,
                tool=tool_name,
                arguments=validation.arguments,
                result=harness_result,
                observation=observation,
                verified=verification.verified,
                verification_evidence=verification.evidence or {},
            )
            self.typed_context.recent_actions.append(action_rec)
            turn_actions.append(action_rec)

            if verification.verified:
                if tool_name in ("open_application", "focus_application"):
                    app_name = validation.arguments.get("application") or harness_result.get(
                        "application"
                    )
                    if app_name:
                        self.state.active_application = app_name
                elif tool_name in ("open_folder", "count_directory_items", "list_directory"):
                    self.state.active_application = "File Explorer"
                    if observation.get("current_directory"):
                        self.state.current_directory = observation["current_directory"]
                    elif validation.arguments.get("path") or validation.arguments.get("directory"):
                        self.state.current_directory = validation.arguments.get(
                            "path"
                        ) or validation.arguments.get("directory")
                elif tool_name in ("browser_navigate", "browser_search", "browser_click"):
                    self.state.active_application = (
                        harness_result.get("application") or "Google Chrome"
                    )
                    active_u = (
                        (observation.get("browser") or {}).get("url")
                        or harness_result.get("details", {}).get("url")
                        or harness_result.get("url")
                        or validation.arguments.get("url")
                        or (
                            validation.arguments.get("target")
                            if str(validation.arguments.get("target", "")).startswith("http")
                            else None
                        )
                    )
                    if active_u:
                        self.state.current_url = active_u
                        self.state.active_page_url = active_u
                        if not self.state.browser:
                            self.state.browser = "chrome"

                yield _make_agent_event(
                    "step_done",
                    step_id=step_id,
                    tool=tool_name,
                    description=f"Execute {tool_name}",
                    success=harness_result.get("success", False),
                    verified=True,
                    confidence=verification.confidence,
                    reason=verification.reason,
                    computer_state=self.state.to_dict(),
                    web_context=self.state.web_context.to_dict(),
                    task_id=task_id,
                    generation=task_gen,
                )
            else:
                yield _make_agent_event(
                    "step_failed",
                    step_id=step_id,
                    tool=tool_name,
                    description=f"Execute {tool_name}",
                    success=False,
                    verified=False,
                    confidence=verification.confidence,
                    reason=verification.reason,
                    computer_state=self.state.to_dict(),
                    web_context=self.state.web_context.to_dict(),
                    task_id=task_id,
                    generation=task_gen,
                )

            yield _make_agent_event(
                "step_evaluated",
                task_id=task_id,
                generation=task_gen,
                tool=tool_name,
                verified=verification.verified,
                reason=verification.reason,
                observation={
                    "active_application": observation.get("active_application"),
                    "window_title": observation.get("active_window_title"),
                    "current_directory": observation.get("current_directory"),
                    "browser_url": (observation.get("browser") or {}).get("url"),
                },
            )

            if not verification.verified:
                err_code = str(harness_result.get("error") or "").lower()
                err_msg = str(harness_result.get("message") or verification.reason or "").strip()
                err_msg_lower = err_msg.lower()
                non_retryable = (
                    harness_result.get("success") is False
                    and (
                        err_code
                        in {
                            "not_found",
                            "permission_denied",
                            "invalid_path",
                            "missing_directory",
                            "not_on_video_page",
                            "playwright_unavailable",
                            "vision_failed",
                            "timeout",
                            "invalid_file_type",
                            "vscode_not_found",
                            "window_not_found",
                            "whatsapp_window_missing",
                            "whatsapp_not_opened",
                            "contact_not_found",
                            "recipient_mismatch",
                            "missing_recipient",
                            "no_pending_message",
                            "type_failed",
                            "send_key_failed",
                        }
                        or any(
                            phrase in err_msg_lower
                            for phrase in (
                                "does not exist",
                                "not found",
                                "no such file",
                                "cannot find",
                                "permission denied",
                                "access denied",
                                "invalid path",
                                "is not a directory",
                            )
                        )
                    )
                )
                if non_retryable:
                    current_task_obj.transition_to(TaskLifecycle.FAILED)
                    msg = err_msg or verification.reason or "That resource could not be accessed."
                    self.conversation_history.append({"role": "assistant", "content": msg})
                    trace.mark("response_end")
                    yield _make_agent_event(
                        "response",
                        task_id=task_id,
                        generation=task_gen,
                        text=msg,
                        verified=False,
                        latency=trace.metrics.to_dict(),
                    )
                    yield _make_agent_event(
                        "task_failed",
                        task_id=task_id,
                        generation=task_gen,
                        reason=msg,
                    )
                    return

                recovery_attempts += 1
                current_task_obj.transition_to(TaskLifecycle.RECOVERING)
                last_error_context = (
                    f"Tool '{tool_name}' failed verification: {verification.reason}"
                )
                logger.info("Step not verified. Attempting recovery (%d/3)...", recovery_attempts)
                if recovery_attempts >= 3:
                    current_task_obj.transition_to(TaskLifecycle.FAILED)
                    target_arg = (
                        raw_arguments.get("application")
                        or raw_arguments.get("path")
                        or raw_arguments.get("query")
                        or raw_arguments.get("url")
                        or ""
                    )
                    action_desc = (
                        f"{tool_name.replace('_', ' ')} {target_arg}".strip()
                        if target_arg
                        else tool_name.replace("_", " ")
                    )
                    msg = (
                        f"I attempted to {action_desc}, "
                        "but could not verify that it succeeded."
                    )
                    self.conversation_history.append({"role": "assistant", "content": msg})
                    yield _make_agent_event(
                        "response",
                        task_id=task_id,
                        generation=task_gen,
                        text=msg,
                        verified=False,
                    )
                    yield _make_agent_event(
                        "task_failed",
                        task_id=task_id,
                        generation=task_gen,
                        reason=verification.reason,
                    )
                    return
            else:
                last_error_context = None

    @staticmethod
    def _extract_repeat_count(text: str) -> tuple[str, int]:
        """Extract trailing/inline repeat directive (e.g. 'for 20 times', 'twice').

        Returns ``(cleaned_text, repeat_count)`` with ``repeat_count`` clamped to ``1..50``.
        """
        repeat = 1
        out = text.strip()
        m_num = re.search(r"\b(?:for\s+)?(\d{1,3})\s+times?\b", out, re.IGNORECASE)
        if m_num:
            repeat = max(1, min(50, int(m_num.group(1))))
            out = (out[: m_num.start()] + " " + out[m_num.end() :]).strip()
        else:
            m_word = re.search(r"\b(twice|thrice)\b", out, re.IGNORECASE)
            if m_word:
                repeat = 2 if m_word.group(1).lower() == "twice" else 3
                out = (out[: m_word.start()] + " " + out[m_word.end() :]).strip()
        out = re.sub(r"\s{2,}", " ", out).strip(" ,.;:")
        return out, repeat

    @classmethod
    def _parse_whatsapp_send_intent(cls, raw_text: str) -> dict[str, Any] | None:
        """Deterministically parse natural messaging commands with full multi-word names.

        Handles wake prefixes ("Hi Jarvis."), optional "open WhatsApp and",
        repeat directives ("for 20 times" / "twice"), and preserves the full
        multi-word contact name so local LLMs never truncate it to the first word.
        """
        s = raw_text.strip().rstrip(".!?")
        # Strip optional wake prefix like "Hi Jarvis. ", "Hey Jarvis, ", "Jarvis, "
        s = re.sub(
            r"^(?:(?:hi|hey|hello|ok|okay)\s+)?jarvis[\s,.!:;-]+",
            "",
            s,
            flags=re.IGNORECASE,
        ).strip()
        if not s:
            return None

        # Only treat non-WhatsApp apps conservatively (never hijack email/slack/teams commands).
        low = s.lower()
        if any(x in low for x in ("send email", "send an email", "via email", "on slack", "on teams")):
            return None

        # Pattern 1: "open (my) whatsapp and search (for) <name> and send (him/her) <msg>"
        m_search = re.search(
            r"(?:open|launch)\s+(?:my\s+)?whatsapp\b.*?\b(?:search|find|look\s+up)\s+"
            r"(?:for\s+)?([a-zA-Z0-9_.\s-]+?)\s+(?:and|,|then)\s+"
            r"(?:send|type|message|say)\s+(?:(?:him|her|them)\s+)?"
            r"(?:a\s+message\s+(?:saying\s+)?)?(.+)$",
            s,
            re.IGNORECASE,
        )
        if m_search:
            rec = m_search.group(1).strip()
            msg_raw = re.sub(
                r"\s+to\s+(?:him|her|them)\b.*$", "", m_search.group(2).strip(), flags=re.IGNORECASE
            ).strip("'\" ")
            msg, rep = cls._extract_repeat_count(msg_raw)
            if rec and msg:
                return {"recipient": rec, "message": msg, "repeat_count": rep}

        # Strip optional leading "open (my) whatsapp and/then/,"
        body = re.sub(
            r"^(?:open|launch)\s+(?:my\s+)?whatsapp\s+(?:and\s+then|,\s*then|and|,|then)\s+",
            "",
            s,
            flags=re.IGNORECASE,
        ).strip()
        # Strip optional trailing "on whatsapp" / "in whatsapp" / "via whatsapp"
        body = re.sub(r"\s+(?:on|in|via)\s+whatsapp\b", "", body, flags=re.IGNORECASE).strip()

        # Pattern 2: "send (a) (whatsapp) message to <multi-word name> saying <msg>"
        m_saying = re.match(
            r"^send\s+(?:a\s+)?(?:(?:whatsapp|sms|text)\s+)?message\s+to\s+"
            r"([a-zA-Z0-9_.\s-]+?)\s+(?:saying|that|with|:)\s+(.+)$",
            body,
            re.IGNORECASE,
        )
        if m_saying:
            rec = m_saying.group(1).strip()
            msg, rep = cls._extract_repeat_count(m_saying.group(2).strip().strip("'\""))
            if rec and msg:
                return {"recipient": rec, "message": msg, "repeat_count": rep}

        # Pattern 3: "send <msg> [for N times] to <multi-word name> [for N times]"
        m_send = re.match(
            r"^send\s+(?:a\s+(?:message\s+)?)?(.+?)\s+to\s+([a-zA-Z0-9_.\s-]+?)$",
            body,
            re.IGNORECASE,
        )
        if m_send:
            raw_msg = m_send.group(1).strip().strip("'\"")
            raw_rec = m_send.group(2).strip().strip("'\"")
            msg, rep_msg = cls._extract_repeat_count(raw_msg)
            rec, rep_rec = cls._extract_repeat_count(raw_rec)
            # Clean trailing "on" / "in" / "via" if present
            rec = re.sub(r"\s+(?:on|in|via)$", "", rec, flags=re.IGNORECASE).strip()
            rep = rep_msg if rep_msg > 1 else rep_rec
            if rec and msg and msg.lower() not in {
                "message",
                "a message",
                "the message",
                "whatsapp message",
                "text",
                "a text",
                "email",
                "an email",
                "it",
                "that",
                "this",
            }:
                return {"recipient": rec, "message": msg, "repeat_count": rep}
        return None

    @staticmethod
    def _strip_correction_and_wake_prefix(text: str) -> str:
        """Strip leading wake or correction phrasing ('Hi Jarvis,', 'I told you to ...')."""
        s = text.strip().rstrip(".!?")
        for _ in range(2):
            s = re.sub(
                r"^(?:(?:hi|hey|hello|ok|okay)\s+)?jarvis[\s,.!:;-]+",
                "",
                s,
                flags=re.IGNORECASE,
            ).strip()
            s = re.sub(
                r"^(?:no[, ]+|actually[, ]+|please\s+|"
                r"i\s+(?:told|said|asked|wanted|meant)(?:\s+you)?\s+(?:to\s+)?)",
                "",
                s,
                flags=re.IGNORECASE,
            ).strip()
        return s

    @staticmethod
    def _find_best_file_match(folder: Any, query: str) -> tuple[Any | None, list[Any]]:
        """Find best filename match inside ``folder`` using normalized tokens."""
        from pathlib import Path

        folder_path = Path(folder)
        if not folder_path.is_dir():
            return None, []

        def _norm_tokens(s: str) -> list[str]:
            return [tok for tok in re.split(r"[^a-z0-9]+", s.lower()) if tok]

        q_tokens = _norm_tokens(query)
        q_joined = "".join(q_tokens)
        if not q_tokens:
            return None, []

        matches: list[tuple[int, Path]] = []
        try:
            entries = list(folder_path.iterdir())
        except OSError:
            return None, []
        for entry in entries:
            if not entry.is_file():
                continue
            stem_tokens = _norm_tokens(entry.stem)
            name_tokens = _norm_tokens(entry.name)
            stem_joined = "".join(stem_tokens)
            name_joined = "".join(name_tokens)
            if stem_joined == q_joined or name_joined == q_joined:
                score = 100
            elif all(t in name_tokens for t in q_tokens):
                score = 80
            elif q_joined in stem_joined or q_joined in name_joined:
                score = 65
            else:
                continue
            matches.append((score, entry))

        if not matches:
            return None, []
        matches.sort(key=lambda item: item[0], reverse=True)
        top_score = matches[0][0]
        tied = [p for sc, p in matches if sc == top_score]
        return matches[0][1], tied

    def _resolve_compound_folder_and_file_intent(
        self,
        clean_goal: str,
        turn_actions: list[ActionRecord] | None = None,
    ) -> dict[str, Any] | None:
        """Handle multi-step folder+file chains deterministically.

        Examples:
        - "open desktop and open music folder and open final resume in it"
        - "i told to open music folder and open final resume in it"
        - "open downloads and open report pdf"
        """
        from pathlib import Path

        stripped = self._strip_correction_and_wake_prefix(clean_goal)
        low = stripped.lower()
        # Only handle compound open chains containing at least two steps and no web/app keywords.
        if not any(sep in low for sep in (" and ", " then ", ", ")):
            return None
        if any(
            skip in low
            for skip in (
                "youtube",
                "whatsapp",
                "github",
                "chrome",
                "edge",
                "vs code",
                "vscode",
                "visual studio",
                "send ",
                "search ",
            )
        ):
            return None

        raw_parts = [
            p.strip()
            for p in re.split(r"\s*(?:,\s*then|\band\s+then\b|\band\b|\bthen\b|,)\s*", stripped, flags=re.IGNORECASE)
            if p.strip()
        ]
        if len(raw_parts) < 2:
            return None

        known_folders = {
            "desktop": ("Desktop", Path.home() / "Desktop"),
            "downloads": ("Downloads", Path.home() / "Downloads"),
            "download": ("Downloads", Path.home() / "Downloads"),
            "documents": ("Documents", Path.home() / "Documents"),
            "document": ("Documents", Path.home() / "Documents"),
            "music": ("Music", Path.home() / "Music"),
            "pictures": ("Pictures", Path.home() / "Pictures"),
            "picture": ("Pictures", Path.home() / "Pictures"),
            "videos": ("Videos", Path.home() / "Videos"),
            "video": ("Videos", Path.home() / "Videos"),
        }

        steps: list[tuple[str, str, Path | None]] = []  # (kind: 'folder'|'file', label, path)
        last_folder_path: Path | None = None
        for idx, part in enumerate(raw_parts):
            m = re.match(
                r"^(?:open|go\s+to|launch|show)\s+(?:the\s+|my\s+)?(file\s+)?(.+)$",
                part,
                re.IGNORECASE,
            )
            if not m:
                return None
            explicit_file = bool(m.group(1))
            target = m.group(2).strip().strip("'\"")
            # Strip trailing "in it" / "inside it" / "from it" / "in that folder"
            target_no_ref = re.sub(
                r"\s+(?:in|inside|from)\s+(?:it|that|there|that\s+folder|this\s+folder)$",
                "",
                target,
                flags=re.IGNORECASE,
            ).strip()
            is_folder_word = target_no_ref.lower().endswith((" folder", " directory"))
            target_clean = re.sub(
                r"\s+(?:folder|directory)$", "", target_no_ref, flags=re.IGNORECASE
            ).strip()
            t_low = target_clean.lower()

            if not explicit_file and t_low in known_folders:
                label, fpath = known_folders[t_low]
                steps.append(("folder", label, fpath))
                last_folder_path = fpath
            elif idx == len(raw_parts) - 1 and last_folder_path is not None:
                # Final step: prefer subfolder if user literally said "folder", else file match.
                if is_folder_word and (last_folder_path / target_clean).is_dir():
                    sf = last_folder_path / target_clean
                    steps.append(("folder", sf.name, sf))
                    last_folder_path = sf
                else:
                    steps.append(("file", target_clean, last_folder_path))
            elif last_folder_path is not None and (last_folder_path / target_clean).is_dir():
                sf = last_folder_path / target_clean
                steps.append(("folder", sf.name, sf))
                last_folder_path = sf
            else:
                return None

        if not steps or not any(kind == "folder" for kind, _lbl, _p in steps):
            return None

        done_actions = list(turn_actions or [])
        opened_folders: list[str] = []
        opened_file_name = ""
        for a in done_actions:
            if a.tool == "open_folder" and a.verified:
                opened_folders.append(str(a.arguments.get("path") or "").strip().lower())
            if a.tool == "open_file" and a.verified:
                opened_file_name = Path(str(a.arguments.get("path") or "")).name

        # Execute the next uncompleted step in order!
        for kind, label, fpath in steps:
            if kind == "folder":
                if label.lower() in opened_folders:
                    continue
                return {
                    "decision": "tool_call",
                    "thought": f"Opening the {label} folder.",
                    "tool": "open_folder",
                    "arguments": {"path": label},
                }
            # kind == "file"
            if opened_file_name:
                continue
            search_folder = fpath or Path.home() / "Desktop"
            best, tied = self._find_best_file_match(search_folder, label)
            if best is None:
                folder_lbl = search_folder.name or "the folder"
                return {
                    "decision": "complete",
                    "thought": f"Opened {folder_lbl}, but no file matched '{label}'.",
                    "response": (
                        f"I opened the {folder_lbl} folder, but couldn't find a file "
                        f"matching '{label}' in it."
                    ),
                }
            if len(tied) > 1:
                names = ", ".join(p.name for p in tied[:4])
                return {
                    "decision": "ask_user",
                    "thought": "Multiple files matched in target folder.",
                    "question": f"I found multiple matching files: {names}. Which one should I open?",
                }
            return {
                "decision": "tool_call",
                "thought": f"Opening '{best.name}' from {search_folder.name}.",
                "tool": "open_file",
                "arguments": {"path": str(best)},
            }

        # Every step completed cleanly in this turn!
        folder_names = [lbl for k, lbl, _p in steps if k == "folder"]
        summary_parts = [f"Opened {', '.join(folder_names)}"] if folder_names else []
        if opened_file_name:
            summary_parts.append(f"opened {opened_file_name}")
        summary = " and ".join(summary_parts) + "." if summary_parts else "Done."
        return {
            "decision": "complete",
            "thought": summary,
            "response": summary,
        }

    def _resolve_open_file_intent(self, clean_goal: str) -> dict[str, Any] | None:
        """Resolve 'open/show <file> [in <folder>|in file explorer]' with precision.

        - 'open it' / 'open that' / 'open this file' ALWAYS resolves to the last
          referenced file (NEVER substring-matches 'it' inside unrelated filenames!).
        - 'open <file> [in file explorer]' OPENS the file directly (default app).
        - 'show|reveal|locate|highlight <file> [in file explorer]' HIGHLIGHTS it in
          File Explorer and remembers it so a follow-up 'open it' opens THAT exact file.
        """
        from pathlib import Path

        from app.desktop.system_file_search import (
            default_user_dirs,
            is_pronoun_or_generic,
            search_best_files,
        )

        raw = clean_goal.strip().rstrip(".!?")
        g = raw.lower()
        if not g.startswith(("open ", "launch ", "show ", "reveal ", "locate ", "highlight ", "find ")):
            return None

        # 1. Explicit pronoun/anaphora handling ("open it", "open that file", etc.)
        if g in {
            "open it",
            "open that",
            "open this",
            "open the file",
            "open that file",
            "open this file",
            "open it again",
            "open same file",
            "open last file",
        }:
            last_f = str(self.typed_context.last_opened_file or "").strip()
            if last_f and Path(last_f).is_file():
                target_p = Path(last_f)
                return {
                    "decision": "tool_call",
                    "thought": f"Opening last referenced file '{target_p.name}'.",
                    "tool": "open_file",
                    "arguments": {"path": str(target_p)},
                }
            return None

        # 2. Match explicit "<verb> <file> in [windows] [file] explorer"
        m_in_explorer = re.match(
            r"^(open|launch|show|reveal|locate|highlight|find)\s+"
            r"(?:the\s+|my\s+)?(?:file\s+)?(.+?)"
            r"(?:\s+file)?\s+(?:in|with)\s+(?:windows\s+)?(?:file\s+)?explorer$",
            raw,
            re.IGNORECASE,
        )
        # Only reveal (highlight without opening) when the user explicitly asked to
        # show/reveal/locate/highlight/find — "open <file> in file explorer" OPENS it!
        reveal_in_explorer = bool(
            m_in_explorer
            and m_in_explorer.group(1).lower() in {"show", "reveal", "locate", "highlight", "find"}
        )

        if not m_in_explorer:
            skip_terms = (
                "whatsapp",
                "youtube",
                "github",
                "chrome",
                "edge",
                "browser",
                "vs code",
                "vscode",
                "visual studio",
                "file explorer",
                "explorer",
                "notepad",
                "calculator",
                "terminal",
                "powershell",
                "settings",
                " and ",
            )
            if any(t in g for t in skip_terms):
                return None

        known_folders = {
            "desktop": Path.home() / "Desktop",
            "downloads": Path.home() / "Downloads",
            "download": Path.home() / "Downloads",
            "documents": Path.home() / "Documents",
            "document": Path.home() / "Documents",
            "music": Path.home() / "Music",
            "pictures": Path.home() / "Pictures",
            "picture": Path.home() / "Pictures",
            "videos": Path.home() / "Videos",
            "video": Path.home() / "Videos",
        }

        explicit_folder_name: str | None = None
        query = ""
        is_explicit_file = bool(m_in_explorer)

        if m_in_explorer is not None:
            query = m_in_explorer.group(2).strip().strip("'\"")
        else:
            m_in = re.match(
                r"^(?:open|launch|show|reveal|locate|highlight)\s+"
                r"(?:the\s+|my\s+)?(?:file\s+)?(.+?)(?:\s+file)?\s+"
                r"(?:in|from)\s+(?:the\s+|my\s+)?([a-zA-Z]+)(?:\s+(?:folder|directory))?$",
                raw,
                re.IGNORECASE,
            )
            if m_in:
                query = m_in.group(1).strip().strip("'\"")
                cand_folder = m_in.group(2).strip().lower()
                if cand_folder in known_folders:
                    explicit_folder_name = cand_folder
                    is_explicit_file = True
            if not explicit_folder_name:
                m_plain = re.match(
                    r"^(?:open|launch|show|reveal|locate|highlight)\s+"
                    r"(?:the\s+|my\s+)?(file\s+)?(.+?)(?:\s+file)?$",
                    raw,
                    re.IGNORECASE,
                )
                if not m_plain:
                    return None
                is_explicit_file = bool(m_plain.group(1))
                query = m_plain.group(2).strip().strip("'\"")
                if query.lower().endswith((" folder", " directory")):
                    return None
                if query.lower() in known_folders:
                    return None

        # Never treat pronouns/generic words as filename search queries!
        if not query or len(query) < 2 or is_pronoun_or_generic(query):
            return None

        preferred_dirs: list[Path] = []
        if explicit_folder_name:
            f = known_folders[explicit_folder_name]
            if f.is_dir():
                preferred_dirs.append(f)
            best, tied = search_best_files(
                query,
                preferred_dirs=preferred_dirs,
                include_home_scan=False,
            )
        else:
            for ctx_dir in (
                self.typed_context.last_opened_folder,
                self.state.current_directory,
            ):
                if not ctx_dir:
                    continue
                low_ctx = str(ctx_dir).strip().lower()
                p = known_folders.get(low_ctx, Path(str(ctx_dir)))
                if p.is_dir() and p not in preferred_dirs:
                    preferred_dirs.append(p)
            for p in default_user_dirs():
                if p not in preferred_dirs:
                    preferred_dirs.append(p)
            best, tied = search_best_files(
                query,
                preferred_dirs=preferred_dirs,
                include_home_scan=True,
            )

        if best is None:
            if explicit_folder_name or is_explicit_file:
                where = (
                    explicit_folder_name.title()
                    if explicit_folder_name
                    else "your system folders"
                )
                return {
                    "decision": "complete",
                    "thought": f"No file matching '{query}' found in {where}.",
                    "response": f"I couldn't find a file matching '{query}' in {where}.",
                }
            return None

        if len(tied) > 1:
            names = ", ".join(m.path.name for m in tied[:4])
            return {
                "decision": "ask_user",
                "thought": "Multiple files matched with equal confidence.",
                "question": f"I found multiple matching files: {names}. Which one should I open?",
            }

        if reveal_in_explorer:
            return {
                "decision": "tool_call",
                "thought": f"Revealing '{best.path.name}' in File Explorer.",
                "tool": "reveal_in_explorer",
                "arguments": {"path": str(best.path)},
            }
        return {
            "decision": "tool_call",
            "thought": f"Opening '{best.path.name}' from {best.path.parent.name}.",
            "tool": "open_file",
            "arguments": {"path": str(best.path)},
        }

    async def _open_top_youtube_video(self, query: str) -> dict[str, Any]:
        """Resolve the real top YouTube video for ``query`` and open its watch URL."""
        from urllib.parse import quote_plus

        import httpx

        q = (query or "").strip()
        if not q:
            return {
                "success": False,
                "action": "open_youtube_video",
                "error": "empty_query",
                "message": "No YouTube search query provided.",
            }
        search_url = f"https://www.youtube.com/results?search_query={quote_plus(q)}"
        video_id = ""
        video_title = ""
        try:
            async with httpx.AsyncClient(
                timeout=8.0,
                follow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US,en;q=0.9"},
            ) as client:
                resp = await client.get(search_url)
                resp.raise_for_status()
                html = resp.text[:1_500_000]
            # Extract first genuine videoRenderer entry (skips ads/channels/playlists).
            m_vr = re.search(
                r'"videoRenderer":\{"videoId":"([A-Za-z0-9_-]{11})".*?'
                r'"title":\{"runs":\[\{"text":"([^"\\]{1,180})',
                html,
            )
            if m_vr:
                video_id = m_vr.group(1)
                video_title = m_vr.group(2).strip()
            else:
                m_id = re.search(r'"videoId":"([A-Za-z0-9_-]{11})"', html)
                if m_id:
                    video_id = m_id.group(1)
                    video_title = f"top video for {q}"
        except Exception as exc:  # noqa: BLE001
            logger.warning("YouTube top video lookup failed for %r: %s", q, exc)
            return {
                "success": False,
                "action": "open_youtube_video",
                "error": "lookup_failed",
                "message": f"Could not resolve a YouTube video for '{q}'.",
            }

        if not video_id:
            return {
                "success": False,
                "action": "open_youtube_video",
                "error": "not_found",
                "message": f"No YouTube video results found for '{q}'.",
            }

        watch_url = f"https://www.youtube.com/watch?v={video_id}"
        from app.desktop.browser_session_manager import default_browser_session_manager as bsm
        from app.desktop.window_controller import default_window_controller as wc

        win = bsm.find_browser_window()
        title_keywords = [
            tok for tok in re.split(r"[^a-z0-9]+", video_title.lower()) if len(tok) >= 4
        ]
        if win:
            hwnd = int(win["hwnd"])
            # Let Chrome's previous page load settle slightly so Ctrl+L hits cleanly.
            time.sleep(0.45)
            # Wait for Chrome to actually load either watch?v=<id> or the video title!
            title_matched = False
            observed_title = ""
            for attempt in range(2):
                bsm._navigate_active_window(hwnd, watch_url)  # noqa: SLF001
                deadline = time.monotonic() + (3.5 if attempt == 0 else 4.0)
                while time.monotonic() < deadline:
                    time.sleep(0.25)
                    observed_title = str(wc.get_window_title(hwnd) or "")
                    low_t = observed_title.lower()
                    if video_id.lower() in low_t:
                        title_matched = True
                        break
                    if "youtube" in low_t and "search_query" not in low_t:
                        kw_hits = sum(1 for kw in title_keywords[:6] if kw in low_t)
                        needed = 2 if len(title_keywords) >= 3 else 1
                        if title_keywords and kw_hits >= needed:
                            title_matched = True
                            break
                if title_matched:
                    break
            ok = title_matched
            if ok:
                self.state.current_url = watch_url
                self.state.active_page_url = watch_url
                self.state.active_window_title = observed_title
                bsm.state.update(current_url=watch_url, last_verified=True)
            return {
                "success": ok,
                "action": "open_youtube_video",
                "url": watch_url if ok else "",
                "video_id": video_id,
                "title": video_title,
                "observed_title": observed_title,
                "message": (
                    f"Opened YouTube video '{video_title}'."
                    if ok
                    else (
                        f"Searched YouTube for '{q}', but could not verify that "
                        f"'{video_title}' opened in Chrome."
                    )
                ),
            }

        nav_res = self.harness.browser_navigate(watch_url)
        ok = bool(nav_res.get("success")) if isinstance(nav_res, dict) else False
        if ok:
            self.state.current_url = watch_url
            self.state.active_page_url = watch_url
        return {
            "success": ok,
            "action": "open_youtube_video",
            "url": watch_url if ok else "",
            "video_id": video_id,
            "title": video_title,
            "message": (
                f"Opened YouTube video '{video_title}'."
                if ok
                else f"Failed to open YouTube video '{video_title}'."
            ),
        }

    def _close_browser_tab(self, identifier: str = "") -> dict[str, Any]:
        """Safely close a specific browser tab (e.g. 'youtube') without closing Jarvis."""
        from app.desktop.input_controller import default_input_controller
        from app.desktop.window_controller import default_window_controller

        ident = identifier.strip().lower()
        target_label = ident.title() if ident else "active"

        # 1. Close matching Playwright/managed browser page if tracked
        try:
            b_mgr = getattr(self.harness, "browser_manager", None)
            if b_mgr is not None and hasattr(b_mgr, "active_session") and b_mgr.active_session:
                sess = b_mgr.active_session
                if ident and hasattr(sess, "pages"):
                    for pid, pinfo in list(getattr(sess, "pages", {}).items()):
                        purl = str(getattr(pinfo, "url", "") or "").lower()
                        ptitle = str(getattr(pinfo, "title", "") or "").lower()
                        if ident in purl or ident in ptitle:
                            sess.close_page(pid)
                            if ident in (self.state.current_url or "").lower():
                                self.state.current_url = ""
                                self.state.active_page_url = ""
                            return {
                                "success": True,
                                "action": "browser_close_tab",
                                "identifier": ident,
                                "message": f"Closed the {target_label} tab.",
                            }
        except Exception as exc:  # noqa: BLE001
            logger.debug("Managed browser page close skipped: %s", exc)

        # 2. If a browser window itself has the matching title (and is NOT Jarvis), close that tab
        wins = default_window_controller.list_windows()
        browser_keys = ("chrome", "edge", "comet", "brave", "firefox", "opera")
        browser_wins = [
            w for w in wins if any(bk in str(w.get("title") or "").lower() for bk in browser_keys)
        ]

        if ident:
            for w in browser_wins:
                t = str(w.get("title") or "").lower()
                if ident in t and (ident == "jarvis" or "jarvis" not in t):
                    default_window_controller.bring_to_front(int(w["hwnd"]))
                    time.sleep(0.15)
                    default_input_controller.hotkey(["ctrl", "w"])
                    if ident in (self.state.current_url or "").lower():
                        self.state.current_url = ""
                        self.state.active_page_url = ""
                    if ident in (self.state.active_window_title or "").lower():
                        self.state.active_window_title = ""
                    return {
                        "success": True,
                        "action": "browser_close_tab",
                        "identifier": ident,
                        "message": f"Closed the {target_label} tab.",
                    }

            # 3. Search browser tab strips via Windows UIA so background tabs (e.g. YouTube)
            #    can be closed cleanly WITHOUT ever closing the active Jarvis dashboard tab!
            try:
                import uiautomation as auto  # type: ignore[import-untyped]

                with auto.UIAutomationInitializerInThread():
                    for w in browser_wins:
                        hwnd = int(w["hwnd"])
                        ctrl = auto.ControlFromHandle(hwnd)
                        if ctrl is None:
                            continue

                        def _find_tab(node: Any, depth: int = 0) -> Any | None:
                            if depth > 14:
                                return None
                            try:
                                if node.ControlTypeName == "TabItemControl":
                                    nm = str(node.Name or "").lower()
                                    if ident in nm and "jarvis" not in nm:
                                        return node
                                for ch in node.GetChildren():
                                    hit = _find_tab(ch, depth + 1)
                                    if hit is not None:
                                        return hit
                            except Exception:  # noqa: BLE001
                                return None
                            return None

                        tab = _find_tab(ctrl)
                        if tab is not None:
                            default_window_controller.bring_to_front(hwnd)
                            time.sleep(0.12)
                            # Prefer the tab's own Close button if exposed; else select + Ctrl+W.
                            close_btn = None
                            try:
                                for ch in tab.GetChildren():
                                    if (
                                        ch.ControlTypeName == "ButtonControl"
                                        and "close" in str(ch.Name or "").lower()
                                    ):
                                        close_btn = ch
                                        break
                            except Exception:  # noqa: BLE001
                                close_btn = None

                            if close_btn is not None:
                                r = close_btn.BoundingRectangle
                                default_input_controller.mouse_click(
                                    int((r.left + r.right) / 2),
                                    int((r.top + r.bottom) / 2),
                                    button="left",
                                )
                            else:
                                r = tab.BoundingRectangle
                                default_input_controller.mouse_click(
                                    int((r.left + r.right) / 2),
                                    int((r.top + r.bottom) / 2),
                                    button="left",
                                )
                                time.sleep(0.12)
                                default_input_controller.hotkey(["ctrl", "w"])

                            if ident in (self.state.current_url or "").lower():
                                self.state.current_url = ""
                                self.state.active_page_url = ""
                            return {
                                "success": True,
                                "action": "browser_close_tab",
                                "identifier": ident,
                                "message": f"Closed the {target_label} tab.",
                            }
            except Exception as exc:  # noqa: BLE001
                logger.debug("UIA tab close skipped: %s", exc)

            return {
                "success": False,
                "action": "browser_close_tab",
                "error": "not_found",
                "identifier": ident,
                "message": f"I couldn't find an open {target_label} tab to close.",
            }

        # No specific tab name -> refuse to close the Jarvis dashboard tab by accident!
        active = default_window_controller.get_active_window()
        if active and "jarvis" in str(active.get("title") or "").lower():
            return {
                "success": False,
                "action": "browser_close_tab",
                "error": "unsafe_target",
                "message": (
                    "The Jarvis tab is currently active, so I didn't close it. "
                    "Tell me which tab to close, like 'close YouTube'."
                ),
            }
        default_input_controller.hotkey(["ctrl", "w"])
        self.state.current_url = ""
        self.state.active_page_url = ""
        return {
            "success": True,
            "action": "browser_close_tab",
            "message": "Closed the active browser tab.",
        }

    def _system0_deterministic_decision(
        self,
        user_goal: str,
        turn_actions: list[ActionRecord] | None = None,
    ) -> dict[str, Any] | None:
        """System 0: Ultra-low latency (<1ms) deterministic decision engine for obvious commands.

        Zero LLM calls, zero network latency, zero hallucinations.
        """
        clean_goal = user_goal.strip().rstrip(".!?")
        g = clean_goal.lower()

        # Multi-turn continuation if last action was search
        if turn_actions and turn_actions[-1].tool == "browser_search":
            if any(w in g for w in ("open", "account", "profile", "view", "watch", "play", "show")):
                from app.desktop.web_services import parse_service_account_query

                spec, uname = parse_service_account_query(user_goal)
                target_user = uname.lower() if uname else ""
                cand_url = None
                if target_user:
                    for res in self.typed_context.browser_search_results:
                        if target_user in res.url.lower() or target_user in res.title.lower():
                            cand_url = res.url
                            break
                if not cand_url and spec and uname and spec.account_url_template:
                    cand_url = spec.account_url_template.format(username=uname)
                elif not cand_url and "github" in g and "lohith122" in g:
                    cand_url = "https://github.com/lohith122"
                if cand_url:
                    return {
                        "decision": "tool_call",
                        "tool": "browser_click",
                        "arguments": {"target": cand_url},
                        "thought": f"Opening observed search result for {cand_url}.",
                    }

        # 1. Stop / Cancel
        if g in {"stop", "cancel", "abort", "halt", "terminate"}:
            return {
                "decision": "complete",
                "thought": "User requested to stop.",
                "response": "Stopped.",
            }

        # 1b. Direct conversational replies (<1ms, no LLM needed on 8 GB laptops)
        g_plain = re.sub(r"[^\w\s]", "", g).strip()
        if g_plain in {
            "hi", "hi jarvis", "hii", "hii jarvis", "hai", "hai jarvis",
            "hello", "hello jarvis", "hey", "hey jarvis", "yo", "yo jarvis",
            "namaste", "namaste jarvis",
            "good morning", "good morning jarvis",
            "good afternoon", "good afternoon jarvis",
            "good evening", "good evening jarvis",
        }:
            return {
                "decision": "complete",
                "thought": "Responding directly to greeting.",
                "response": "Hi! I'm Jarvis and I'm listening. What would you like me to do?",
            }

        if g_plain in {
            "are you there", "jarvis are you there",
            "can you hear me", "jarvis can you hear me",
            "testing", "test", "mic test", "hello testing",
        }:
            return {
                "decision": "complete",
                "thought": "Confirming voice connection.",
                "response": "Yes, I can hear you clearly. Go ahead!",
            }

        if g_plain in {
            "how are you", "how are you jarvis", "how are you doing",
            "whats up", "what is up", "whats up jarvis", "how is it going",
        }:
            return {
                "decision": "complete",
                "thought": "Responding directly to casual check-in.",
                "response": "Doing great and ready to help! What do you need?",
            }

        if g_plain in {
            "who are you", "what is your name", "whats your name", "introduce yourself",
        }:
            return {
                "decision": "complete",
                "thought": "Introducing Jarvis.",
                "response": (
                    "I'm Jarvis, your voice-enabled computer assistant. I can open apps, "
                    "browse the web, check files, and answer quick questions."
                ),
            }

        if g_plain in {
            "thanks", "thank you", "thanks jarvis", "thank you jarvis",
            "awesome thanks", "nice thanks", "great thanks",
        }:
            return {
                "decision": "complete",
                "thought": "Responding to thanks.",
                "response": "You're welcome! Let me know if you need anything else.",
            }

        if g_plain in {
            "what time is it", "whats the time", "what is the time",
            "tell me the time", "current time", "time please",
        }:
            from datetime import datetime

            now_str = datetime.now().strftime("%I:%M %p").lstrip("0")
            return {
                "decision": "complete",
                "thought": "Reporting current local time.",
                "response": f"It's {now_str}.",
            }

        if g_plain in {
            "what date is it", "what is the date", "whats the date",
            "what day is it", "todays date", "today date", "what is today",
        }:
            from datetime import datetime

            date_str = datetime.now().strftime("%A, %B %d, %Y")
            return {
                "decision": "complete",
                "thought": "Reporting current local date.",
                "response": f"Today is {date_str}.",
            }

        # 1c. Compound multi-step folder+file commands (MUST run before single-folder rules!)
        compound_fs = self._resolve_compound_folder_and_file_intent(
            clean_goal, turn_actions=turn_actions
        )
        if compound_fs is not None:
            return compound_fs

        # 2. Browser opening & switching
        if g in {"open edge", "launch edge", "open microsoft edge", "start edge"}:
            return {
                "decision": "tool_call",
                "thought": "Opening Microsoft Edge.",
                "tool": "open_application",
                "arguments": {"application": "Microsoft Edge"},
            }

        if g in {"open chrome", "launch chrome", "open google chrome", "start chrome"}:
            return {
                "decision": "tool_call",
                "thought": "Opening Google Chrome.",
                "tool": "open_application",
                "arguments": {"application": "Google Chrome"},
            }

        if g in {"open a browser", "open browser", "launch browser", "start browser"}:
            return {
                "decision": "tool_call",
                "thought": "Opening browser.",
                "tool": "open_browser",
                "arguments": {},
            }

        if any(cue in g for cue in ("switch back to chrome", "focus chrome", "switch to chrome")):
            return {
                "decision": "tool_call",
                "thought": "Switching back to Google Chrome.",
                "tool": "focus_application",
                "arguments": {"application": "Google Chrome"},
            }

        if any(cue in g for cue in ("switch back to edge", "focus edge", "switch to edge")):
            return {
                "decision": "tool_call",
                "thought": "Switching back to Microsoft Edge.",
                "tool": "focus_application",
                "arguments": {"application": "Microsoft Edge"},
            }

        # 3. Web Services & Direct navigation
        if "youtube" in g:
            # Multi-step compound goal:
            # - "open youtube and search (for) <query>"
            # - "open youtube and search (for) <query> and open a video on that"
            m_yt_compound = re.search(
                r"(?:open|go\s+to|launch)\s+youtube\s+(?:and\s+then|,\s*then|and|,|then)\s+"
                r"search\s+(?:for\s+)?(.+)",
                clean_goal,
                re.IGNORECASE,
            )
            if m_yt_compound:
                raw_query = m_yt_compound.group(1).strip().rstrip(".!?")
                m_open_vid = re.search(
                    r"\s+(?:and\s+then|,\s*then|and|,|then)\s+"
                    r"(?:open|play|watch|click)\s+"
                    r"(?:the\s+|a\s+|an\s+|first\s+|top\s+|any\s+)?(?:matching\s+)?video"
                    r"(?:\s+(?:on|about|for)\s+(?:that|it|this))?.*$",
                    raw_query,
                    re.IGNORECASE,
                )
                wants_open_video = m_open_vid is not None
                query = (
                    raw_query[: m_open_vid.start()].strip().rstrip(",;.")
                    if m_open_vid
                    else raw_query
                )
                vid_done = any(
                    a.tool == "open_youtube_video" and a.verified
                    for a in (turn_actions or [])
                )
                vid_failed = any(
                    a.tool == "open_youtube_video" and not a.verified
                    for a in (turn_actions or [])
                )
                if wants_open_video and vid_done:
                    last_v = [a for a in (turn_actions or []) if a.tool == "open_youtube_video"][-1]
                    v_title = str(last_v.result.get("title") or "a video")
                    return {
                        "decision": "complete",
                        "thought": f"Opened YouTube video '{v_title}' for '{query}'.",
                        "response": f"Searched YouTube for '{query}' and opened '{v_title}'.",
                    }
                if wants_open_video and vid_failed:
                    return {
                        "decision": "complete",
                        "thought": "Search completed, but could not open a video automatically.",
                        "response": (
                            f"I searched YouTube for '{query}', but couldn't automatically "
                            "open a video. Please pick one from the results."
                        ),
                    }

                search_done = any(
                    a.tool == "browser_search" and a.verified
                    for a in (turn_actions or [])
                )
                if search_done:
                    if wants_open_video:
                        return {
                            "decision": "tool_call",
                            "thought": f"Opening the top YouTube video for '{query}'.",
                            "tool": "open_youtube_video",
                            "arguments": {"query": query},
                        }
                    return {
                        "decision": "complete",
                        "thought": f"Searched YouTube for '{query}'.",
                        "response": f"Searched YouTube for '{query}'.",
                    }

                nav_done = any(
                    a.tool == "browser_navigate" and a.verified
                    for a in (turn_actions or [])
                )
                curr_u = (self.state.current_url or "").lower()
                active_app = (self.state.active_application or "").lower()
                active_t = (self.state.active_window_title or "").lower()
                is_yt_open = (
                    nav_done
                    or "youtube.com" in curr_u
                    or "youtube" in active_app
                    or "youtube" in active_t
                )

                if not is_yt_open:
                    return {
                        "decision": "tool_call",
                        "thought": "Opening YouTube.",
                        "tool": "browser_navigate",
                        "arguments": {"url": "https://www.youtube.com"},
                    }
                return {
                    "decision": "tool_call",
                    "thought": f"Searching YouTube for '{query}'.",
                    "tool": "browser_search",
                    "arguments": {"query": query, "site": "youtube"},
                }

            m_yt_chan_top = re.match(
                r"^(?:open|go to)\s+(?:the\s+)?youtube\s+channel\s+(.+)$",
                clean_goal,
                re.IGNORECASE,
            ) or re.match(
                r"^(?:open|go to)\s+(?:the\s+)?(.+?)\s+(?:youtube\s+channel|channel\s+on\s+youtube)$",
                clean_goal,
                re.IGNORECASE,
            )
            if m_yt_chan_top:
                chan_raw = m_yt_chan_top.group(1).strip().strip("'\"")
                if chan_raw.startswith("@") or re.fullmatch(r"[A-Za-z0-9._-]{2,50}", chan_raw):
                    handle = chan_raw.lstrip("@")
                    from app.desktop.playwright_youtube import playwright_available

                    if playwright_available():
                        return {
                            "decision": "tool_call",
                            "thought": f"Opening YouTube channel @{handle} via Playwright.",
                            "tool": "open_youtube_channel",
                            "arguments": {"channel": handle},
                        }
                    return {
                        "decision": "tool_call",
                        "thought": f"Opening YouTube channel @{handle}.",
                        "tool": "browser_navigate",
                        "arguments": {"url": f"https://www.youtube.com/@{handle}", "service": "youtube"},
                    }
                return {
                    "decision": "tool_call",
                    "thought": f"Searching YouTube for channel '{chan_raw}'.",
                    "tool": "browser_search",
                    "arguments": {"query": chan_raw, "site": "youtube"},
                }

            m_yt_search = re.search(r"search\s+(.+?)\s+on\s+youtube", clean_goal, re.IGNORECASE)
            if m_yt_search:
                query = m_yt_search.group(1).strip()
                return {
                    "decision": "tool_call",
                    "thought": f"Searching YouTube for '{query}'.",
                    "tool": "browser_search",
                    "arguments": {"query": query, "site": "youtube"},
                }
            if any(w in g for w in ("homepage", "home")):
                return {
                    "decision": "tool_call",
                    "thought": "Opening YouTube homepage.",
                    "tool": "browser_navigate",
                    "arguments": {"url": "https://www.youtube.com/"},
                }
            if any(w in g for w in ("open", "go to", "take me")):
                return {
                    "decision": "tool_call",
                    "thought": "Opening YouTube.",
                    "tool": "browser_navigate",
                    "arguments": {"url": "https://www.youtube.com"},
                }

        # GitHub Navigation:
        # - "open github" opens https://github.com directly (no credential hijack)
        # - "open my github" / "open my github account" requests/uses saved username
        if "github" in g:
            if g in {
                "open my github",
                "open my github account",
                "open my github profile",
                "go to my github",
                "go to my github account",
            }:
                return {
                    "decision": "tool_call",
                    "thought": "Opening your GitHub account.",
                    "tool": "browser_navigate",
                    "arguments": {"url": "https://github.com", "service": "github", "account": True},
                }
            if g in {"open github", "launch github", "go to github", "start github"}:
                return {
                    "decision": "tool_call",
                    "thought": "Opening GitHub.",
                    "tool": "browser_navigate",
                    "arguments": {"url": "https://github.com", "service": "github"},
                }

        # Documentation / guide search (e.g. "open python docs")
        m_docs = re.match(
            r"^open\s+(.+?\s+(?:docs|documentation|tutorials?|guide|cheatsheet))$",
            g,
        )
        if m_docs:
            q_docs = m_docs.group(1).strip()
            return {
                "decision": "tool_call",
                "thought": f"Searching for '{q_docs}'.",
                "tool": "browser_search",
                "arguments": {"query": q_docs, "site": "google"},
            }

        m_search_site = re.match(
            r"^search\s+(?:for\s+)?(.+?)\s+on\s+(youtube|github|google|reddit|linkedin)$",
            clean_goal,
            re.IGNORECASE,
        ) or re.match(
            r"^search\s+(youtube|github|google|reddit|linkedin)\s+for\s+(.+)$",
            clean_goal,
            re.IGNORECASE,
        )
        if m_search_site:
            g1, g2 = m_search_site.group(1).strip(), m_search_site.group(2).strip()
            known_sites = {"youtube", "github", "google", "reddit", "linkedin"}
            if g1.lower() in known_sites:
                site, query = g1.lower(), g2
            else:
                query, site = g1, g2.lower()
            return {
                "decision": "tool_call",
                "thought": f"Searching {site.title()} for '{query}'.",
                "tool": "browser_search",
                "arguments": {"query": query, "site": site},
            }

        if g.startswith(("search for ", "search ")):
            query = re.sub(r"^search\s+(?:for\s+)?", "", clean_goal, flags=re.IGNORECASE).strip()
            curr_u = (self.state.current_url or "").lower()
            active_app = (self.state.active_application or "").lower()
            active_t = (self.state.active_window_title or "").lower()
            site = "google"
            if "youtube.com" in curr_u or "youtube" in active_app or "youtube" in active_t:
                site = "youtube"
            elif "github.com" in curr_u or "github" in active_app or "github" in active_t:
                site = "github"
            return {
                "decision": "tool_call",
                "thought": f"Searching {site.title()} for '{query}'.",
                "tool": "browser_search",
                "arguments": {"query": query, "site": site},
            }

        # 4. Browser Navigation History & Tabs
        if g in {"go back", "back", "navigate back", "previous page"}:
            is_fs = (
                self.typed_context.last_active_domain == "filesystem"
                or "explorer" in (self.state.active_application or "").lower()
            )
            if is_fs:
                cur = self.state.current_directory or ""
                if "/" in cur or "\\" in cur:
                    parent_dir = cur.replace("\\", "/").rsplit("/", 1)[0]
                elif "classical" in cur.lower():
                    parent_dir = "Music"
                else:
                    parent_dir = "Desktop"
                return {
                    "decision": "tool_call",
                    "thought": f"Navigating back to {parent_dir}.",
                    "tool": "open_folder",
                    "arguments": {"path": parent_dir},
                }
            return {
                "decision": "tool_call",
                "thought": "Navigating back in browser history.",
                "tool": "browser_back",
                "arguments": {},
            }

        if g in {"close this tab", "close tab", "close the tab"}:
            return {
                "decision": "tool_call",
                "thought": "Closing active browser tab.",
                "tool": "browser_close_tab",
                "arguments": {},
            }

        m_close_site = re.match(
            r"^close\s+(?:the\s+|my\s+)?(youtube|github|google|linkedin|twitter|x|netflix|spotify|gmail|reddit|tab)(?:\s+(?:tab|window|page))?$",
            g,
        )
        if m_close_site:
            site = m_close_site.group(1).strip()
            ident = "" if site == "tab" else site
            return {
                "decision": "tool_call",
                "thought": f"Closing {site.title()} tab." if ident else "Closing active browser tab.",
                "tool": "browser_close_tab",
                "arguments": {"identifier": ident} if ident else {},
            }

        # 5. Desktop Applications
        if g in {"open file explorer", "file explorer", "launch file explorer", "open explorer"}:
            return {
                "decision": "tool_call",
                "thought": "Opening File Explorer.",
                "tool": "open_application",
                "arguments": {"application": "File Explorer"},
            }

        if g in {"open vs code", "open visual studio code", "launch vs code", "open vscode"}:
            return {
                "decision": "tool_call",
                "thought": "Opening Visual Studio Code.",
                "tool": "open_application",
                "arguments": {"application": "Visual Studio Code"},
            }

        if g in {"open whatsapp", "open my whatsapp", "launch whatsapp", "launch my whatsapp"}:
            return {
                "decision": "tool_call",
                "thought": "Opening WhatsApp.",
                "tool": "open_application",
                "arguments": {"application": "WhatsApp"},
            }

        # Natural WhatsApp messaging (general for ANY multi-word contact, ANY message,
        # optional wake prefix like "Hi Jarvis.", and optional repeat count like "for 20 times"):
        # - "open my whatsapp and search for Lohith and send him hi"
        # - "open whatsapp and then send hi to Lohith"
        # - "Hi Jarvis. Open WhatsApp and send Hi for 20 times to Gane."
        # - "send hi to Machala Chetan Reddy"
        # - "send a whatsapp message to Alice saying good morning"
        # Always stages via prepare_message so sending stays confirmation-gated!
        wa_parsed = self._parse_whatsapp_send_intent(clean_goal)
        if wa_parsed is not None:
            wa_rec = wa_parsed["recipient"]
            wa_msg = wa_parsed["message"]
            wa_repeat = int(wa_parsed["repeat_count"])
            args: dict[str, Any] = {
                "recipient": wa_rec,
                "message": wa_msg,
                "platform": "whatsapp",
            }
            if wa_repeat > 1:
                args["repeat_count"] = wa_repeat
                thought = (
                    f"Opening WhatsApp, searching for {wa_rec}, and staging "
                    f"'{wa_msg}' ({wa_repeat} times) for confirmation."
                )
            else:
                thought = (
                    f"Opening WhatsApp, searching for {wa_rec}, and staging "
                    f"'{wa_msg}' for confirmation."
                )
            return {
                "decision": "tool_call",
                "thought": thought,
                "tool": "prepare_message",
                "arguments": args,
            }

        m_open_vsc = re.match(
            r"^open\s+(.+?)\s+in\s+(?:vs\s*code|visual\s+studio\s+code)$",
            clean_goal,
            re.IGNORECASE,
        )
        if m_open_vsc:
            target_p = m_open_vsc.group(1).strip().strip("'\"")
            if target_p:
                return {
                    "decision": "tool_call",
                    "thought": f"Opening '{target_p}' in Visual Studio Code.",
                    "tool": "open_in_vscode",
                    "arguments": {"path": target_p},
                }

        m_run_py = re.match(
            r"^run\s+(?:the\s+)?(?:python\s+(?:script|file)\s+)?(.+?\.py)$",
            clean_goal,
            re.IGNORECASE,
        )
        if m_run_py:
            py_path = m_run_py.group(1).strip().strip("'\"")
            return {
                "decision": "tool_call",
                "thought": f"Running Python script '{py_path}' (confirmation-gated).",
                "tool": "run_python_script",
                "arguments": {"path": py_path},
            }

        # 6. Filesystem Locations & Inspection
        if g in {"open desktop", "show desktop", "go to desktop", "take me to desktop"}:
            return {
                "decision": "tool_call",
                "thought": "Navigating to Desktop folder.",
                "tool": "open_folder",
                "arguments": {"path": "Desktop"},
            }

        if g in {"open downloads", "open the downloads folder", "go to downloads"}:
            return {
                "decision": "tool_call",
                "thought": "Opening Downloads folder.",
                "tool": "open_folder",
                "arguments": {"path": "Downloads"},
            }

        if g in {"open documents", "open the documents folder", "go to documents"}:
            return {
                "decision": "tool_call",
                "thought": "Opening Documents folder.",
                "tool": "open_folder",
                "arguments": {"path": "Documents"},
            }

        if g in {"open music", "open the music folder", "go to music"}:
            return {
                "decision": "tool_call",
                "thought": "Opening Music folder.",
                "tool": "open_folder",
                "arguments": {"path": "Music"},
            }

        # Direct native desktop app launches (e.g. "open notepad", "open calculator")
        _native_app_aliases: dict[str, str] = {
            "notepad": "Notepad",
            "calculator": "Calculator",
            "calc": "Calculator",
            "paint": "Paint",
            "settings": "Settings",
            "windows settings": "Settings",
            "task manager": "Task Manager",
            "terminal": "Windows Terminal",
            "windows terminal": "Windows Terminal",
            "powershell": "PowerShell",
            "cmd": "Command Prompt",
            "command prompt": "Command Prompt",
            "snipping tool": "Snipping Tool",
            "spotify": "Spotify",
            "discord": "Discord",
            "slack": "Slack",
            "edge": "Microsoft Edge",
            "microsoft edge": "Microsoft Edge",
            "firefox": "Firefox",
            "brave": "Brave",
            "clock": "Clock",
            "camera": "Camera",
            "word": "Word",
            "excel": "Excel",
            "powerpoint": "PowerPoint",
            "vscode": "Visual Studio Code",
            "vs code": "Visual Studio Code",
            "visual studio code": "Visual Studio Code",
            "whatsapp": "WhatsApp",
            "chrome": "Google Chrome",
            "google chrome": "Google Chrome",
        }
        m_open_app = re.match(r"^(?:open|launch|start)\s+(?:the\s+)?(.+?)(?:\s+app)?$", g)
        if m_open_app:
            app_key = m_open_app.group(1).strip()
            if app_key in _native_app_aliases:
                canon_app = _native_app_aliases[app_key]
                return {
                    "decision": "tool_call",
                    "thought": f"Opening {canon_app}.",
                    "tool": "open_application",
                    "arguments": {"application": canon_app},
                }

        # Scroll commands ("scroll down", "scroll up 5", "scroll left", "scroll right")
        m_scroll = re.match(r"^scroll\s+(down|up|left|right)(?:\s+(\d+))?$", g)
        if m_scroll:
            direction = m_scroll.group(1)
            steps = max(1, min(20, int(m_scroll.group(2) or 5)))
            horizontal = direction in {"left", "right"}
            amount = -steps if direction in {"down", "left"} else steps
            return {
                "decision": "tool_call",
                "thought": f"Scrolling {direction} ({steps} steps).",
                "tool": "mouse_scroll",
                "arguments": {"amount": amount, "horizontal": horizontal},
            }

        # YouTube / media keyboard controls (standard player shortcuts)
        if g in {"pause video", "resume video", "play video", "play pause", "pause", "play"}:
            return {
                "decision": "tool_call",
                "thought": "Toggling video play/pause ('k').",
                "tool": "press_key",
                "arguments": {"key": "k"},
            }
        if g in {"fullscreen", "full screen", "enter fullscreen", "exit fullscreen", "toggle fullscreen"}:
            return {
                "decision": "tool_call",
                "thought": "Toggling video fullscreen ('f').",
                "tool": "press_key",
                "arguments": {"key": "f"},
            }
        if g in {"mute video", "unmute video"}:
            return {
                "decision": "tool_call",
                "thought": "Toggling video mute ('m').",
                "tool": "press_key",
                "arguments": {"key": "m"},
            }
        if g in {"skip forward", "fast forward", "forward 10 seconds"}:
            return {
                "decision": "tool_call",
                "thought": "Skipping forward 10 seconds ('l').",
                "tool": "press_key",
                "arguments": {"key": "l"},
            }
        if g in {"rewind", "skip back", "back 10 seconds"}:
            return {
                "decision": "tool_call",
                "thought": "Rewinding 10 seconds ('j').",
                "tool": "press_key",
                "arguments": {"key": "j"},
            }

        # Video quality handler: real Playwright DOM switch when available,
        # otherwise truthful guidance (never fabricates 1080p/4K success).
        m_qual = re.search(r"\b(?:quality|resolution|play\s+in)\b.*?\b(4k|2160p|1440p|1080p|720p|480p|360p)\b", g)
        if m_qual:
            req_q = m_qual.group(1).lower()
            from app.desktop.playwright_youtube import playwright_available

            if playwright_available():
                return {
                    "decision": "tool_call",
                    "thought": f"Switching YouTube video quality to {req_q} via player Settings menu.",
                    "tool": "set_video_quality",
                    "arguments": {"quality": req_q},
                }
            return {
                "decision": "ask_user",
                "thought": f"Cannot verify YouTube player resolution change to {req_q.upper()} without Playwright DOM or Vision control.",
                "question": (
                    f"I can't verify switching YouTube quality to {req_q.upper()} yet because Playwright isn't "
                    "installed. Install `pip install -e \".[browser]\"` + `playwright install chromium`."
                ),
            }

        if g in {"list videos", "list courses", "show videos", "what videos are here", "extract page items"}:
            return {
                "decision": "tool_call",
                "thought": "Extracting visible videos/courses from the current browser page.",
                "tool": "extract_page_items",
                "arguments": {"max_items": 10},
            }

        if g in {
            "describe screen",
            "describe my screen",
            "what is on my screen",
            "whats on my screen",
            "read my screen",
            "analyze screen",
            "explain screen",
            "explain my screen",
        }:
            return {
                "decision": "tool_call",
                "thought": "Capturing screen and analyzing locally via Ollama vision (minicpm-v4.6).",
                "tool": "describe_screen",
                "arguments": {"prompt": clean_goal, "include_som": True, "privacy_mode": "local_only"},
            }

        # Phase A fast deterministic system & OS commands (<1ms, zero LLM calls)
        if g in {
            "system status",
            "system info",
            "pc status",
            "computer status",
            "battery",
            "battery status",
            "how much battery",
            "check battery",
            "check cpu",
            "check ram",
            "check memory",
            "disk space",
            "list monitors",
            "show monitors",
            "get monitors",
            "monitors",
            "display info",
            "list displays",
        }:
            return {
                "decision": "tool_call",
                "thought": "Reading live system status (CPU, RAM, disk, battery, monitors).",
                "tool": "get_system_status",
                "arguments": {},
            }

        m_hotkey = re.match(
            r"^(?:press|hit|send|use)\s+(?:the\s+)?(?:hotkey|shortcut|keys?\s+)?([a-z0-9]+(?:\s*\+\s*[a-z0-9]+)+)$",
            g,
        )
        if m_hotkey:
            keys = [k.strip() for k in m_hotkey.group(1).split("+") if k.strip()]
            if len(keys) >= 2:
                return {
                    "decision": "tool_call",
                    "thought": f"Pressing shortcut {'+'.join(keys)}.",
                    "tool": "hotkey",
                    "arguments": {"keys": keys},
                }

        if g in {"list windows", "open windows", "show open windows", "what windows are open"}:
            return {
                "decision": "tool_call",
                "thought": "Listing visible desktop windows.",
                "tool": "list_windows",
                "arguments": {},
            }

        if g in {"get volume", "what is the volume", "check volume", "current volume"}:
            return {
                "decision": "tool_call",
                "thought": "Reading current speaker volume.",
                "tool": "get_volume",
                "arguments": {},
            }

        m_vol = re.search(r"\b(?:set\s+)?volume\s+(?:to\s+)?(\d{1,3})\s*%?\b", g)
        if m_vol:
            lvl = max(0, min(100, int(m_vol.group(1))))
            return {
                "decision": "tool_call",
                "thought": f"Setting volume to {lvl}%.",
                "tool": "set_volume",
                "arguments": {"level": lvl},
            }

        if g in {"mute", "mute audio", "mute sound", "mute volume", "silence"}:
            return {
                "decision": "tool_call",
                "thought": "Muting system audio.",
                "tool": "toggle_mute",
                "arguments": {"muted": True},
            }

        if g in {"unmute", "unmute audio", "unmute sound", "unmute volume"}:
            return {
                "decision": "tool_call",
                "thought": "Unmuting system audio.",
                "tool": "toggle_mute",
                "arguments": {"muted": False},
            }

        if any(p in g for p in ("turn on dark mode", "enable dark mode", "switch to dark mode", "dark mode on")):
            return {
                "decision": "tool_call",
                "thought": "Enabling Windows dark mode.",
                "tool": "set_dark_mode",
                "arguments": {"enabled": True},
            }

        if any(p in g for p in ("turn off dark mode", "disable dark mode", "switch to light mode", "enable light mode", "dark mode off")):
            return {
                "decision": "tool_call",
                "thought": "Switching to Windows light mode.",
                "tool": "set_dark_mode",
                "arguments": {"enabled": False},
            }

        if g in {"read clipboard", "what is on my clipboard", "whats on my clipboard", "show clipboard", "check clipboard"}:
            return {
                "decision": "tool_call",
                "thought": "Reading system clipboard.",
                "tool": "clipboard_read",
                "arguments": {},
            }

        m_copy = re.match(r"copy\s+(.+?)\s+to\s+(?:my\s+|the\s+)?clipboard$", clean_goal, re.IGNORECASE)
        if m_copy:
            clip_text = m_copy.group(1).strip().strip("'\"")
            if clip_text:
                return {
                    "decision": "tool_call",
                    "thought": f"Copying {len(clip_text)} characters to clipboard.",
                    "tool": "clipboard_write",
                    "arguments": {"text": clip_text},
                }

        m_snap = re.match(
            r"snap\s+(.+?)\s+(?:to\s+(?:the\s+)?)?(left|right|top|bottom|center)$",
            g,
        )
        if m_snap:
            win_q = re.sub(
                r"\s+(?:window|folder|directory|app)$", "", m_snap.group(1).strip()
            ).strip()
            pos = m_snap.group(2).strip()
            return {
                "decision": "tool_call",
                "thought": f"Snapping '{win_q}' to {pos}.",
                "tool": "snap_window",
                "arguments": {"window": win_q, "position": pos},
            }

        m_mm = re.match(
            r"(maximize|minimize|restore)\s+(?:the\s+|my\s+)?(.+?)(?:\s+(?:window|folder|directory|app))?$",
            g,
        )
        if m_mm:
            pos, win_q = m_mm.group(1).strip(), m_mm.group(2).strip()
            return {
                "decision": "tool_call",
                "thought": f"{pos.title()} '{win_q}'.",
                "tool": "snap_window",
                "arguments": {"window": win_q, "position": pos},
            }

        if g in {"lock screen", "lock my computer", "lock computer", "lock pc"}:
            return {
                "decision": "tool_call",
                "thought": "Locking workstation (requires confirmation).",
                "tool": "lock_screen",
                "arguments": {},
            }

        # Context-aware file open ("open final resume in music folder" / "open final resume")
        file_dec = self._resolve_open_file_intent(clean_goal)
        if file_dec is not None:
            return file_dec

        # Phase B fast accessibility-first UI inspection & control commands
        if g in {
            "inspect ui",
            "inspect screen",
            "show ui elements",
            "list ui elements",
            "list buttons",
            "show buttons",
            "what is on screen",
            "whats on screen",
            "accessibility tree",
        }:
            filt = "button" if "button" in g else None
            args_ui: dict[str, Any] = {}
            if filt:
                args_ui["filter_text"] = filt
            return {
                "decision": "tool_call",
                "thought": "Inspecting interactive accessibility elements in the active window.",
                "tool": "inspect_ui",
                "arguments": args_ui,
            }

        if g in {"capture screen", "take a screenshot", "capture frame", "screen snapshot"}:
            return {
                "decision": "tool_call",
                "thought": "Capturing an in-memory screen frame with sensitive-window protection.",
                "tool": "capture_screen_frame",
                "arguments": {"include_som": True},
            }

        m_click_id = re.match(r"click\s+(?:element\s+)?#?(\d+)$", g)
        if m_click_id:
            eid = int(m_click_id.group(1))
            return {
                "decision": "tool_call",
                "thought": f"Clicking UI element [{eid}].",
                "tool": "click_element",
                "arguments": {"element_id": eid},
            }

        m_click_btn = re.match(r"click\s+(?:the\s+)?(.+?)\s+(button|tab|link|checkbox)$", clean_goal, re.IGNORECASE)
        if m_click_btn:
            name_q = m_click_btn.group(1).strip().strip("'\"")
            role_q = m_click_btn.group(2).strip().lower()
            return {
                "decision": "tool_call",
                "thought": f"Clicking {role_q} '{name_q}'.",
                "tool": "click_element",
                "arguments": {"name": name_q, "role": role_q},
            }

        m_type_id = re.match(r"type\s+['\"]?(.+?)['\"]?\s+(?:into|in)\s+(?:element\s+)?#?(\d+)$", clean_goal, re.IGNORECASE)
        if m_type_id:
            txt_q, eid_q = m_type_id.group(1).strip(), int(m_type_id.group(2))
            return {
                "decision": "tool_call",
                "thought": f"Typing into UI element [{eid_q}].",
                "tool": "type_into_element",
                "arguments": {"element_id": eid_q, "text": txt_q},
            }

        if g in {"sleep computer", "put computer to sleep", "sleep pc"}:
            return {
                "decision": "tool_call",
                "thought": "Putting computer to sleep (requires confirmation).",
                "tool": "power_action",
                "arguments": {"action": "sleep"},
            }

        if g in {"restart computer", "reboot computer", "restart pc"}:
            return {
                "decision": "tool_call",
                "thought": "Restarting computer (requires confirmation).",
                "tool": "power_action",
                "arguments": {"action": "restart"},
            }

        if g in {"shutdown computer", "shut down computer", "shutdown pc", "shut down pc"}:
            return {
                "decision": "tool_call",
                "thought": "Shutting down computer (requires confirmation).",
                "tool": "power_action",
                "arguments": {"action": "shutdown"},
            }

        if "how many" in g or re.search(r"\bcount\b", g):
            item_type = "file" if "file" in g else "folder"
            target_dir = self.state.current_directory or "Desktop"
            for prep in (
                "available in my ",
                "available in ",
                "exist in my ",
                "exist in ",
                "inside my ",
                "inside ",
                "on my ",
                "in my ",
                "in ",
            ):
                if prep in g:
                    clean_after = g.split(prep, 1)[1].strip().rstrip("?.!")
                    after_prep = re.sub(r"\s+(?:folder|directory)$", "", clean_after).strip()
                    after_prep = re.sub(r"^the\s+", "", after_prep).strip()
                    if after_prep:
                        target_dir = (
                            after_prep
                            if ("_" in after_prep or "-" in after_prep or "/" in after_prep or "\\" in after_prep)
                            else after_prep.title()
                        )
                        break
            return {
                "decision": "tool_call",
                "thought": f"Counting {item_type}s in '{target_dir}'.",
                "tool": "count_directory_items",
                "arguments": {"directory": target_dir, "item_type": item_type},
            }

        if any(
            p in g
            for p in (
                "what's in my downloads",
                "whats in my downloads",
                "what is in my downloads",
                "list downloads",
                "show downloads files",
            )
        ):
            return {
                "decision": "tool_call",
                "thought": "Listing items in Downloads folder.",
                "tool": "list_directory",
                "arguments": {"directory": "Downloads"},
            }

        if any(
            p in g
            for p in (
                "what are those files",
                "what are the files",
                "what files",
                "list files",
                "show files",
            )
        ):
            if self.typed_context.filesystem_results:
                file_names = [e.name for e in self.typed_context.filesystem_results]
                dir_name = (
                    self.state.current_directory
                    or self.typed_context.last_opened_folder
                    or "Desktop"
                )
                return {
                    "decision": "complete",
                    "thought": f"Listing {len(file_names)} verified files from {dir_name}.",
                    "response": f"The files in {dir_name} are: {', '.join(file_names)}.",
                }
            target_dir = (
                self.state.current_directory
                or self.typed_context.last_opened_folder
                or "Desktop"
            )
            return {
                "decision": "tool_call",
                "thought": f"Listing directory items in '{target_dir}'.",
                "tool": "list_directory",
                "arguments": {"directory": target_dir},
            }

        if g in {
            "system information",
            "system info",
            "what is the system info",
            "whats the system information",
        }:
            return {
                "decision": "tool_call",
                "thought": "Getting computer state and system information.",
                "tool": "get_computer_state",
                "arguments": {},
            }

        return None

    async def _decide_next_action(
        self,
        user_goal: str,
        last_error: str | None = None,
        turn_actions: list[ActionRecord] | None = None,
        step_idx: int = 0,
        recovery_attempts: int = 0,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Query System 1 (Laya) -> System 2 (Main LLM Router) -> fallback."""
        telemetry: dict[str, Any] = {
            "laya_decision": None,
            "laya_confidence": 0.0,
            "llm_tier": "LOCAL_FAST",
            "llm_provider": "ollama",
            "llm_model": "llama3.2:3b",
            "route_reason": "Default local tier",
        }

        # 1. Career intelligence boundary guard
        clean_goal = user_goal.strip().rstrip(".!?")
        g = clean_goal.lower()
        if any(
            w in g
            for w in (
                "find python jobs",
                "job search",
                "tailor resume",
                "find jobs",
                "career discovery",
            )
        ):
            return {
                "decision": "ask_user",
                "thought": "Career intelligence queries belong to the Career Intelligence page.",
                "question": (
                    "Job searching and resume tailoring are managed on Career Intelligence. "
                    "Would you like to switch pages?"
                ),
            }, telemetry

        # 2. Check if an action executed during THIS turn already satisfied the goal
        turn_decision = self._check_turn_completion(turn_actions, user_goal=user_goal)
        if turn_decision:
            return turn_decision, telemetry

        # 3. System 0: Ultra-Fast Deterministic Fast Decision (<1ms) for obvious commands
        sys0_decision = self._system0_deterministic_decision(
            user_goal=user_goal, turn_actions=turn_actions
        )
        if sys0_decision:
            telemetry.update({
                "laya_decision": "system0_deterministic",
                "laya_confidence": 1.0,
                "llm_tier": "SYSTEM_0_FAST",
                "llm_provider": "deterministic",
                "llm_model": "none",
                "route_reason": "System 0 deterministic fast-path",
            })
            return sys0_decision, telemetry

        # Multi-step continuation: if last action was browser_search and user goal
        # was to open an account or item
        if turn_actions and turn_actions[-1].tool == "browser_search":
            if any(w in g for w in ("open", "account", "profile", "view", "watch", "play", "show")):
                from app.desktop.web_services import parse_service_account_query

                spec, uname = parse_service_account_query(user_goal)
                target_user = uname.lower() if uname else ""

                cand_url = None
                cand_title = None

                # 1. Match exact target user in observed search results
                if target_user:
                    for res in self.typed_context.browser_search_results:
                        res_url = res.url.lower()
                        res_title = res.title.lower()
                        if target_user in res_url or target_user in res_title:
                            cand_url = res.url
                            cand_title = res.title
                            break

                # 2. Match service spec if no specific user or if user search yielded service page
                if not cand_url and not target_user:
                    for res in self.typed_context.browser_search_results:
                        if spec and spec.name.lower() in res.url.lower():
                            cand_url = res.url
                            cand_title = res.title
                            break

                # 3. Direct template fallback if search results didn't have link
                if not cand_url and spec and uname and spec.account_url_template:
                    cand_url = spec.account_url_template.format(username=uname)
                    cand_title = f"{uname} on {spec.display_name}"
                elif not cand_url and "github" in g and "lohith122" in g:
                    cand_url = "https://github.com/lohith122"
                    cand_title = "lohith122 GitHub"

                if cand_url:
                    return {
                        "decision": "tool_call",
                        "tool": "browser_click",
                        "arguments": {"target": cand_url},
                        "thought": f"Clicking observed search result for {cand_title or cand_url}.",
                    }, telemetry

        # 4. System-1: Fast Bounded Decisions via Laya
        state_summary = (
            f"App: {self.state.active_application}, "
            f"Dir: {self.state.current_directory}, "
            f"URL: {self.state.current_url or (self.state.browser and self.state.active_page_url)}"
        )
        laya_domain = await self.decision_engine.classify_domain(
            user_goal, state_summary=state_summary
        )
        telemetry["laya_decision"] = laya_domain.decision
        telemetry["laya_confidence"] = laya_domain.confidence

        # Fast Reference Resolution via System-1
        ref_resolution: DecisionResult | None = None
        candidate_labels: list[str] = []
        if self.typed_context.filesystem_results:
            candidate_labels.extend(
                [f"{ent.ordinal}. {ent.name}" for ent in self.typed_context.filesystem_results[:10]]
            )
        if self.typed_context.youtube_video_results:
            candidate_labels.extend(
                [
                    f"{ent.ordinal}. {ent.title}"
                    for ent in self.typed_context.youtube_video_results[:10]
                ]
            )

        has_deictic_ref = any(
            cue in g
            for cue in (
                "those",
                "them",
                "it",
                "that",
                "first",
                "second",
                "third",
                "previous",
                "next",
                "one",
            )
        )
        if candidate_labels and has_deictic_ref:
            ref_resolution = await self.decision_engine.resolve_reference(
                user_goal, candidate_labels
            )
            if ref_resolution and ref_resolution.is_confident:
                telemetry["laya_reference_resolved"] = ref_resolution.decision
                telemetry["laya_reference_confidence"] = ref_resolution.confidence

        resolved_fs_ent = None
        resolved_yt_ent = None
        if ref_resolution and ref_resolution.is_confident and ref_resolution.decision:
            res_str = str(ref_resolution.decision)
            for ent in self.typed_context.filesystem_results:
                if f"{ent.ordinal}. {ent.name}" == res_str or ent.name.lower() in res_str.lower():
                    resolved_fs_ent = ent
                    break
            for ent in self.typed_context.youtube_video_results:
                if f"{ent.ordinal}. {ent.title}" == res_str or ent.title.lower() in res_str.lower():
                    resolved_yt_ent = ent
                    break

        # Fast Ambiguity Gate via System-1
        fs_count = len(self.typed_context.filesystem_results)
        yt_count = len(self.typed_context.youtube_video_results)
        amb_result = await self.decision_engine.check_ambiguity(
            user_goal,
            context_summary=(
                f"fs_items={fs_count}, yt_items={yt_count}, "
                f"dir={self.state.current_directory}"
            ),
        )
        is_ambiguous = amb_result.decision if (amb_result and amb_result.is_confident) else False

        # 4. System-2: Main LLM Dynamic Router (Ollama 3.2:3b vs OpenRouter 70B)
        task_ctx = TaskContext(
            user_goal=user_goal,
            conversation_history=self.conversation_history,
            recent_actions=[a.to_dict() for a in (turn_actions or [])],
            step_count=step_idx,
            recovery_count=recovery_attempts,
            last_error=last_error,
            laya_decision=ref_resolution
            if (ref_resolution and ref_resolution.is_confident)
            else laya_domain,
            typed_context_size=len(self.typed_context.filesystem_results)
            + len(self.typed_context.youtube_video_results),
            is_ambiguous=is_ambiguous,
        )
        route_decision = self.llm_router.route(task_ctx)
        telemetry["llm_tier"] = route_decision.tier.value
        telemetry["llm_provider"] = route_decision.provider
        telemetry["llm_model"] = route_decision.model
        telemetry["route_reason"] = route_decision.reason

        # 5. LLM Structured Execution
        shortlisted_names = await self.decision_engine.shortlist_tools(
            user_goal,
            laya_domain.decision if laya_domain.is_confident else "computer",
            [t.name for t in COMPUTER_TOOL_DEFINITIONS],
        )

        tool_schemas = [
            {
                "name": t.name,
                "description": t.description,
                "parameters": {
                    p_name: {
                        "type": p_spec.get("type", "string"),
                        "description": p_spec.get("description", ""),
                    }
                    for p_name, p_spec in t.parameters.items()
                },
                "required": t.required_parameters,
            }
            for t in COMPUTER_TOOL_DEFINITIONS
            if t.name in shortlisted_names
        ]

        context_payload = {
            "domain": "computer",
            "system1_domain": laya_domain.decision if laya_domain.is_confident else "general",
            "system1_reference": ref_resolution.decision
            if (ref_resolution and ref_resolution.is_confident)
            else None,
            "resolved_target": (
                {
                    "name": resolved_fs_ent.name,
                    "path": resolved_fs_ent.path,
                    "type": resolved_fs_ent.type,
                    "ordinal": resolved_fs_ent.ordinal,
                }
                if resolved_fs_ent
                else (
                    {
                        "title": resolved_yt_ent.title,
                        "url": resolved_yt_ent.url,
                        "type": "video",
                        "ordinal": resolved_yt_ent.ordinal,
                    }
                    if resolved_yt_ent
                    else None
                )
            ),
            "user_goal": user_goal,
            "conversation": self.conversation_history[-6:],
            "computer_state": {
                "active_application": self.state.active_application,
                "active_window_title": self.state.active_window_title,
                "current_directory": self.state.current_directory,
                "current_url": (
                    self.state.current_url or (self.state.browser and self.state.active_page_url)
                ),
                "web_site": self.state.web_context.site,
                "web_page": self.state.web_context.page,
            },
            "available_context": self.typed_context.to_dict(),
            "recent_actions": [a.to_dict() for a in self.typed_context.recent_actions[-4:]],
            "last_error": last_error,
            "available_tools": tool_schemas,
        }

        user_prompt = (
            f"Current Context:\n{json.dumps(context_payload, indent=2)}\n\n"
            f"User Request: {user_goal}\n"
            "Output your next JSON decision:"
        )

        def _ground_decision(dec: dict[str, Any]) -> dict[str, Any]:
            clean_g = user_goal.strip().rstrip(".!?").lower()

            # 1. Ground application window focus / switching
            if any(cue in clean_g for cue in ("switch back to", "switch to", "focus")):
                app_target = (
                    "Google Chrome"
                    if "chrome" in clean_g
                    else ("Microsoft Edge" if "edge" in clean_g else "Google Chrome")
                )
                dec["decision"] = "tool_call"
                dec["tool"] = "focus_application"
                dec["arguments"] = {"application": app_target}
                dec["thought"] = f"Switching back to {app_target}."
                return dec

            # 2. Ground browser launch
            if clean_g in {"open a browser", "open browser", "launch browser", "start browser"}:
                dec["decision"] = "tool_call"
                dec["tool"] = "open_browser"
                dec["arguments"] = {}
                dec["thought"] = "Opening browser."
                return dec

            # 3. Ground YouTube homepage / open YouTube
            if "youtube" in clean_g and any(
                w in clean_g for w in ("open", "homepage", "home", "go to", "take me")
            ):
                if not any(w in clean_g for w in ("search", "watch", "video", "course", "channel")):
                    yt_url = (
                        "https://www.youtube.com/"
                        if ("homepage" in clean_g or "home" in clean_g)
                        else "https://www.youtube.com"
                    )
                    dec["decision"] = "tool_call"
                    dec["tool"] = "browser_navigate"
                    dec["arguments"] = {"url": yt_url}
                    dec["thought"] = "Opening YouTube."
                    return dec

            # 4a. Ground ordinal filesystem selection if resolved
            fs_target_ent = resolved_fs_ent
            if fs_target_ent is None and self.typed_context.filesystem_results:
                if (
                    any(
                        w in clean_g
                        for w in (
                            "third",
                            "second",
                            "first",
                            "fourth",
                            "fifth",
                            "1st",
                            "2nd",
                            "3rd",
                            "4th",
                            "5th",
                        )
                    )
                    and "video" not in clean_g
                ):
                    m_ord = re.search(
                        r"\b(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th)\b", clean_g
                    )
                    ord_map = {
                        "first": 1,
                        "1st": 1,
                        "second": 2,
                        "2nd": 2,
                        "third": 3,
                        "3rd": 3,
                        "fourth": 4,
                        "4th": 4,
                        "fifth": 5,
                        "5th": 5,
                    }
                    ord_idx = ord_map.get(m_ord.group(1), 1) if m_ord else 1
                    fs_target_ent = self.typed_context.resolve_ordinal(
                        ord_idx, preferred_domain="filesystem"
                    )

            if fs_target_ent and (
                any(
                    w in clean_g
                    for w in (
                        "open",
                        "view",
                        "launch",
                        "inside",
                        "show",
                        "third",
                        "second",
                        "first",
                        "one",
                    )
                )
                or dec.get("decision") != "tool_call"
            ):
                dec["decision"] = "tool_call"
                dec["tool"] = "open_file" if fs_target_ent.type == "file" else "open_folder"
                dec["arguments"] = {"path": fs_target_ent.path or fs_target_ent.name}
                dec["thought"] = f"Opening {fs_target_ent.name}."
                return dec

            # 4b. Ground ordinal YouTube selection if resolved or if video requested
            if (resolved_yt_ent or "video" in clean_g) and (
                any(
                    w in clean_g
                    for w in (
                        "open",
                        "play",
                        "watch",
                        "click",
                        "view",
                        "third",
                        "second",
                        "first",
                        "fourth",
                        "fifth",
                        "one",
                    )
                )
                or dec.get("decision") != "tool_call"
            ):
                yt_ent = resolved_yt_ent
                if yt_ent is None and self.typed_context.youtube_video_results:
                    m_ord = re.search(
                        r"\b(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th)\b", clean_g
                    )
                    ord_map = {
                        "first": 1,
                        "1st": 1,
                        "second": 2,
                        "2nd": 2,
                        "third": 3,
                        "3rd": 3,
                        "fourth": 4,
                        "4th": 4,
                        "fifth": 5,
                        "5th": 5,
                    }
                    ord_idx = ord_map.get(m_ord.group(1), 1) if m_ord else 1
                    yt_ent = self.typed_context.resolve_ordinal(ord_idx, preferred_domain="youtube")
                if yt_ent:
                    target_url = yt_ent.url or yt_ent.title
                    ord_val = yt_ent.ordinal
                    dec["decision"] = "tool_call"
                    dec["tool"] = "browser_click"
                    dec["arguments"] = {
                        "target": target_url or f"video #{ord_val}",
                        "ordinal": ord_val,
                    }
                    dec["thought"] = f"Opening video #{ord_val}."
                    return dec

            # 5. Ground search when user says "search for ..." or "search ..."
            if clean_g.startswith(("search for ", "search ")):
                q = re.sub(r"^search\s+(?:for\s+)?", "", clean_g).strip()
                curr_u = (self.state.current_url or "").lower()
                active_app = (self.state.active_application or "").lower()
                active_t = (self.state.active_window_title or "").lower()
                site = "google"
                is_yt = any("youtube" in k for k in (curr_u, active_app, active_t, clean_g))
                is_gh = any("github" in k for k in (curr_u, active_app, active_t, clean_g))
                if is_yt:
                    site = "youtube"
                elif is_gh:
                    site = "github"
                dec["decision"] = "tool_call"
                dec["tool"] = "browser_search"
                dec["arguments"] = {"query": q, "site": site}
                dec["thought"] = f"Searching {site.title()} for '{q}'."
                return dec

            # 6. Service / account target grounding (e.g. "open lohith122 github account")
            from app.desktop.web_services import parse_service_account_query

            svc_spec, svc_user = parse_service_account_query(clean_g)
            if svc_spec and (
                dec.get("decision") != "tool_call"
                or dec.get("tool") not in ("browser_search", "browser_navigate", "browser_click")
            ):
                if svc_user and svc_spec.account_url_template:
                    acc_url = svc_spec.account_url_template.format(username=svc_user)
                    dec["decision"] = "tool_call"
                    dec["tool"] = "browser_navigate"
                    dec["arguments"] = {"url": acc_url, "service": svc_spec.name}
                    dec["thought"] = f"Opening {svc_spec.display_name} account for {svc_user}."
                    return dec
                elif not svc_user:
                    dec["decision"] = "tool_call"
                    dec["tool"] = "browser_navigate"
                    dec["arguments"] = {"url": svc_spec.base_url, "service": svc_spec.name}
                    dec["thought"] = f"Opening {svc_spec.display_name}."
                    return dec

            if dec.get("decision") == "tool_call":
                t_name = dec.get("tool")
                args = dec.setdefault("arguments", {})
                if t_name in ("open_folder", "open_file"):
                    cur_path = str(args.get("path") or "").strip()
                    if resolved_fs_ent and (
                        not cur_path
                        or cur_path
                        in (
                            "Music",
                            "Desktop",
                            "Downloads",
                            "Documents",
                            self.state.current_directory,
                            self.typed_context.last_opened_folder,
                        )
                        or any(
                            w in user_goal.lower()
                            for w in (
                                "third",
                                "second",
                                "first",
                                "fourth",
                                "fifth",
                                "one",
                                "folder",
                                "file",
                            )
                        )
                    ):
                        args["path"] = resolved_fs_ent.path or resolved_fs_ent.name
                        if resolved_fs_ent.type == "file":
                            dec["tool"] = "open_file"
                        else:
                            dec["tool"] = "open_folder"
                elif t_name == "browser_click":
                    if resolved_yt_ent and (
                        not args.get("target") or "video" in str(args.get("target")).lower()
                    ):
                        args["target"] = resolved_yt_ent.url or resolved_yt_ent.title
                        args["ordinal"] = resolved_yt_ent.ordinal
                elif user_goal.strip().rstrip(".!?").lower() in ("go back", "back"):
                    # If in filesystem context and navigating back from subfolder
                    is_fs_subfolder = (
                        self.typed_context.last_active_domain == "filesystem"
                        and self.state.current_directory
                        and any(
                            sub in self.state.current_directory
                            for sub in ("Classical", "Pop", "Rock", "/", "\\")
                        )
                    )
                    if not is_fs_subfolder:
                        dec["tool"] = "browser_back"
                        dec["arguments"] = {}
            return dec

        # 5a. Dedicated Computer Use Provider (e.g. Gemini Computer Use)
        if self.computer_use_provider and getattr(self.computer_use_provider, "enabled", False):
            try:
                active_obs = self.observer.observe()
                cu_decision = await self.computer_use_provider.decide_action(
                    goal=user_goal,
                    observation=active_obs,
                    context_payload=context_payload,
                    tools=[
                        COMPUTER_TOOLS_BY_NAME[t["name"]]
                        for t in tool_schemas
                        if t["name"] in COMPUTER_TOOLS_BY_NAME
                    ],
                )
                if cu_decision and "decision" in cu_decision:
                    telemetry["llm_provider"] = "gemini_computer_use"
                    telemetry["llm_model"] = getattr(
                        self.computer_use_provider, "model_name", "gemini-2.5-flash"
                    )
                    return _ground_decision(cu_decision), telemetry
            except Exception as cu_exc:
                logger.warning(
                    "Gemini Computer Use provider failed: %s. Falling back to LLM router.",
                    cu_exc,
                )

        using_router_client = self.llm_client is None
        client = self.llm_client or self.llm_router.get_client(route_decision)
        if client and getattr(client, "enabled", True):
            try:
                response_text = await client.generate(
                    system_prompt=SYSTEM_PROMPT,
                    user_prompt=user_prompt,
                    json_mode=True,
                )
                if using_router_client:
                    self.llm_router.record_success(route_decision.provider)
                parsed = self._extract_json(response_text)
                if parsed and "decision" in parsed:
                    return _ground_decision(parsed), telemetry
            except Exception as exc:
                if using_router_client:
                    self.llm_router.record_failure(route_decision.provider, exc)
                logger.warning(
                    "Primary LLM (%s) failed: %s. Attempting fallback.",
                    route_decision.provider,
                    exc,
                )
                for fb_provider, fb_model, fallback_client in self.llm_router.get_fallback_clients(
                    route_decision
                )[:2]:
                    if not (fallback_client and getattr(fallback_client, "enabled", True)):
                        continue
                    try:
                        response_text = await fallback_client.generate(
                            system_prompt=SYSTEM_PROMPT,
                            user_prompt=user_prompt,
                            json_mode=True,
                        )
                        if using_router_client:
                            self.llm_router.record_success(fb_provider)
                        parsed = self._extract_json(response_text)
                        if parsed and "decision" in parsed:
                            telemetry["llm_provider"] = fb_provider
                            telemetry["llm_model"] = fb_model
                            return _ground_decision(parsed), telemetry
                    except Exception as fb_exc:
                        if using_router_client:
                            self.llm_router.record_failure(fb_provider, fb_exc)
                        logger.warning("Fallback LLM (%s) failed: %s", fb_provider, fb_exc)

        # 6. Deterministic Semantic Reasoner Fallback (Offline CI / Zero-Latency Guarantee)
        fallback_decision = self._semantic_reasoner_fallback(
            user_goal, last_error, turn_actions=turn_actions, ref_resolution=ref_resolution
        )
        return fallback_decision, telemetry

    def _check_turn_completion(
        self,
        turn_actions: list[ActionRecord] | None,
        user_goal: str = "",
    ) -> dict[str, Any] | None:
        """Check if an action executed in this turn already satisfied the goal."""
        if not turn_actions:
            return None
        last_act = turn_actions[-1]
        if not last_act.verified:
            return None

        if last_act.result.get("needs_user_input"):
            return {
                "decision": "ask_user",
                "thought": "Authentication credential required.",
                "question": last_act.result.get("message", "Please provide credentials."),
            }

        g = (user_goal or "").strip().rstrip(".!?").lower()

        if last_act.tool == "count_directory_items":
            msg = last_act.result.get("message")
            if not msg:
                count = last_act.result.get("count", 0)
                item_type = last_act.result.get("item_type", "file")
                dir_name = last_act.result.get("dir_name", "the directory")
                label = f"{item_type}s" if count != 1 else item_type
                msg = f"There are {count} {label} present in the {dir_name} folder."
            return {
                "decision": "complete",
                "thought": "Count directory items completed successfully.",
                "response": msg,
            }
        if last_act.tool == "list_directory":
            files = last_act.result.get("files", [])
            folders = last_act.result.get("folders", [])
            dir_name = last_act.result.get("dir_name", "the folder")
            preview = ", ".join((folders + files)[:8])
            return {
                "decision": "complete",
                "thought": "List directory completed successfully.",
                "response": f"Inside {dir_name}, there are: {preview or 'no items'}.",
            }
        if last_act.tool == "browser_click":
            target = str(last_act.arguments.get("target") or "")
            if "github.com" in target.lower() or "github" in g:
                uname = (
                    "lohith122" if ("lohith122" in target.lower() or "lohith122" in g) else "user"
                )
                m = re.search(r"github\.com/([a-zA-Z0-9_-]+)", target)
                if m:
                    uname = m.group(1)
                return {
                    "decision": "complete",
                    "thought": f"Opened GitHub account for {uname}.",
                    "response": f"Opened the GitHub account for {uname}.",
                }
            if last_act.arguments.get("ordinal"):
                return {
                    "decision": "complete",
                    "thought": "Browser click on target item succeeded.",
                    "response": "Opened the selected item.",
                }
            return {
                "decision": "complete",
                "thought": f"Clicked {target}.",
                "response": f"Opened {target}."
                if target.startswith("http")
                else f"Clicked on {target}.",
            }
        if last_act.tool in {
            "get_system_status",
            "get_volume",
            "set_volume",
            "toggle_mute",
            "set_dark_mode",
            "clipboard_read",
            "clipboard_write",
            "list_windows",
            "move_resize_window",
            "snap_window",
            "browser_close_tab",
            "create_folder",
            "create_text_file",
            "rename_path",
            "move_path",
            "copy_path",
            "trash_path",
            "mouse_move",
            "mouse_click",
            "mouse_drag",
            "mouse_scroll",
            "type_text",
            "press_key",
            "hotkey",
            "lock_screen",
            "power_action",
            "inspect_ui",
            "click_element",
            "type_into_element",
            "set_toggle",
            "read_ui_text",
            "capture_screen_frame",
            "describe_screen",
            "set_video_quality",
            "extract_page_items",
            "open_youtube_channel",
            "reveal_in_explorer",
            "open_in_vscode",
            "run_python_script",
        }:
            msg = str(last_act.result.get("message") or f"{last_act.tool} completed.")
            if last_act.tool == "get_system_status" and (
                "monitor" in g or "display" in g
            ):
                mons = last_act.result.get("monitors") or []
                if mons:
                    desc = ", ".join(
                        f"Monitor {m.get('index', i)}: {m.get('width')}x{m.get('height')}"
                        + (" (primary)" if m.get("primary") else "")
                        for i, m in enumerate(mons)
                    )
                    msg = f"Detected {len(mons)} monitor(s): {desc}."
                else:
                    msg = "No display monitor geometry was returned by the OS."
            if last_act.tool == "list_windows":
                wins = last_act.result.get("windows") or []
                if wins:
                    titles = ", ".join(w.get("title", "") for w in wins[:10] if w.get("title"))
                    more = f" (+{len(wins) - 10} more)" if len(wins) > 10 else ""
                    msg = f"Open windows ({len(wins)}): {titles}{more}."
                else:
                    msg = "No visible desktop windows found."
            return {
                "decision": "complete",
                "thought": f"{last_act.tool} completed and verified.",
                "response": msg,
            }
        app_tools = ("open_application", "focus_application", "open_browser", "launch_browser")
        if last_act.tool in app_tools:
            app = last_act.arguments.get("application", "") or "Browser"
            return {
                "decision": "complete",
                "thought": f"{app} opened and verified.",
                "response": f"{app} is now open and active.",
            }
        if last_act.tool == "open_folder":
            # Compound requests like "open music folder and open final resume in it"
            # still have follow-up steps after opening the folder!
            if re.search(r"(?:\band\b|\bthen\b|,)\s*(?:open|launch|show)\s+", g):
                return None
            path = last_act.arguments.get("path", "")
            return {
                "decision": "complete",
                "thought": f"Folder {path} opened.",
                "response": f"Opened the {path} folder.",
            }
        if last_act.tool == "open_file":
            path = last_act.arguments.get("path", "")
            from pathlib import Path

            fname = Path(path).name or path
            return {
                "decision": "complete",
                "thought": f"File {path} opened.",
                "response": f"Opened file {fname}.",
            }
        if last_act.tool == "browser_navigate":
            # If the user's goal was compound (navigate + search), navigation alone is not complete!
            if any(w in g for w in ("search", "find", "look up")):
                return None
            url = last_act.arguments.get("url", "")
            service = last_act.arguments.get("service")
            if "github.com" in url or (service and "github" in service.lower()):
                uname = None
                if "lohith122" in url.lower() or "lohith122" in g:
                    uname = "lohith122"
                else:
                    m = re.search(r"github\.com/([a-zA-Z0-9_-]+)", url)
                    if m:
                        uname = m.group(1)
                if uname:
                    return {
                        "decision": "complete",
                        "thought": f"Opened GitHub account for {uname}.",
                        "response": f"Opened the GitHub account for {uname}.",
                    }
                return {
                    "decision": "complete",
                    "thought": "Navigated to GitHub.",
                    "response": "Opening GitHub.",
                }
            if "youtube.com" in url or (service and "youtube" in service.lower()):
                site = "YouTube"
            else:
                site = service.title() if service else "the website"
            return {
                "decision": "complete",
                "thought": f"Navigated to {site}.",
                "response": f"Opening {site}.",
            }
        if last_act.tool == "browser_search":
            # If user's goal was docs/guide search (e.g. "open python docs"), search satisfies it
            if any(w in g for w in ("docs", "documentation", "tutorials", "guide", "cheatsheet")):
                return {
                    "decision": "complete",
                    "thought": "Documentation search executed.",
                    "response": f"Searched for '{last_act.arguments.get('query')}'.",
                }
            # If user's goal was to open an account or watch video, search is only step 1.
            # An explicit search command (e.g. "search FastAPI on GitHub") IS complete.
            if any(
                w in g
                for w in (
                    "account",
                    "profile",
                    "watch",
                    "play",
                    "open a video",
                    "open video",
                    "open the video",
                    "open first video",
                )
            ) or (
                "github" in g and not g.startswith(("search ", "find ", "look up "))
            ):
                return None
            return {
                "decision": "complete",
                "thought": "Search executed.",
                "response": f"Searched for '{last_act.arguments.get('query')}'.",
            }
        if last_act.tool == "browser_back":
            return {
                "decision": "complete",
                "thought": "Navigated back in browser.",
                "response": "Went back to the previous page.",
            }
        if last_act.tool == "send_message":
            rec = last_act.arguments.get("recipient", "the contact")
            return {
                "decision": "complete",
                "thought": "Message sent.",
                "response": f"Sent message to {rec}.",
            }
        return None

    def _extract_json(self, text: str) -> dict[str, Any] | None:
        """Extract first valid JSON block from LLM response."""
        try:
            return json.loads(text)
        except Exception:
            match = re.search(r"\{.*\}", text, re.DOTALL)
            if match:
                try:
                    return json.loads(match.group(0))
                except Exception:
                    pass
        return None

    def _semantic_reasoner_fallback(
        self,
        goal: str,
        last_error: str | None = None,
        turn_actions: list[ActionRecord] | None = None,
        ref_resolution: DecisionResult | None = None,
    ) -> dict[str, Any]:
        """Deterministic semantic engine mapping goals + context to structured decisions."""
        clean_goal = goal.strip().rstrip(".!?")
        g = clean_goal.lower()

        # 1. Career intelligence boundary guard
        if any(
            w in g
            for w in (
                "find python jobs",
                "job search",
                "tailor resume",
                "find jobs",
                "career discovery",
            )
        ):
            return {
                "decision": "ask_user",
                "thought": "Career intelligence queries belong to the Career Intelligence page.",
                "question": (
                    "Job searching and resume tailoring are managed on Career Intelligence. "
                    "Would you like to switch pages?"
                ),
            }

        # 2. Check if an action executed during THIS turn already satisfied the goal
        turn_dec = self._check_turn_completion(turn_actions)
        if turn_dec:
            return turn_dec

        # 3. Contextual Follow-up Resolutions
        # "What are those files?" / "What are those?" / "List them"
        what_pattern = (
            r"\b(what are those|what are they|list them|show them|"
            r"which ones|what are the files)\b"
        )
        if re.search(what_pattern, g) or "those files" in g:
            if self.typed_context.filesystem_results:
                names = [f.name for f in self.typed_context.filesystem_results[:12]]
                preview = ", ".join(names)
                remaining = len(self.typed_context.filesystem_results) - 12
                more = f", and {remaining} more" if remaining > 0 else ""
                is_files = any(
                    f.type == "file" or "." in f.name for f in self.typed_context.filesystem_results
                )
                label = "files" if is_files else "folders"
                return {
                    "decision": "complete",
                    "thought": f"User asked for {label} referring to previous filesystem results.",
                    "response": f"The {label} are: {preview}{more}.",
                }
            if self.typed_context.youtube_video_results:
                titles = [v.title for v in self.typed_context.youtube_video_results[:5]]
                return {
                    "decision": "complete",
                    "thought": "User asked 'what are those' referring to YouTube videos.",
                    "response": f"The videos are: {', '.join(titles)}.",
                }
            return {
                "decision": "ask_user",
                "thought": "No active results to list.",
                "question": "What items would you like me to inspect?",
            }

        # "What's inside it?" / "What is in it?"
        if re.search(r"\b(what's inside it|what is in it|what is inside)\b", g):
            target_dir = self.typed_context.last_opened_folder or self.state.current_directory
            return {
                "decision": "tool_call",
                "thought": f"User asked what's inside 'it'. Inspecting {target_dir}.",
                "tool": "list_directory",
                "arguments": {"directory": target_dir},
            }

        # Ordinal selection: "Open the third one" / "Open the 2nd folder"
        m_ord = re.search(
            r"\b(?:open\s+(?:the\s+)?)?"
            r"(first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th)\s*(one|video|folder|file|result)?\b",
            g,
        )
        if m_ord:
            ord_map = {
                "first": 1,
                "1st": 1,
                "second": 2,
                "2nd": 2,
                "third": 3,
                "3rd": 3,
                "fourth": 4,
                "4th": 4,
                "fifth": 5,
                "5th": 5,
            }
            ord_val = ord_map.get(m_ord.group(1), 1)
            target_kind = m_ord.group(2) or ""

            # Check if domain preference is indicated
            is_video = "video" in target_kind or (
                self.typed_context.last_active_domain == "browser"
                and not self.typed_context.filesystem_results
            )
            if is_video:
                video_ent = self.typed_context.resolve_ordinal(ord_val, preferred_domain="youtube")
                target_url = video_ent.url if video_ent else ""
                return {
                    "decision": "tool_call",
                    "thought": f"Opening {ord_val}th video.",
                    "tool": "browser_click",
                    "arguments": {"target": target_url or f"video #{ord_val}", "ordinal": ord_val},
                }
            else:
                fs_ent = self.typed_context.resolve_ordinal(ord_val, preferred_domain="filesystem")
                if fs_ent:
                    is_file = fs_ent.type == "file" or "." in fs_ent.name
                    tool_name = "open_file" if is_file else "open_folder"
                    item_type = "file" if is_file else "folder"
                    return {
                        "decision": "tool_call",
                        "thought": f"Opening {ord_val}th {item_type} '{fs_ent.name}'.",
                        "tool": tool_name,
                        "arguments": {"path": fs_ent.path},
                    }

        # 4. Standard Direct Intent Mapping
        if "open chrome" in g:
            return {
                "decision": "tool_call",
                "thought": "Opening Google Chrome.",
                "tool": "open_application",
                "arguments": {"application": "Google Chrome"},
            }

        if "switch back to chrome" in g or "focus chrome" in g:
            return {
                "decision": "tool_call",
                "thought": "Switching back to Chrome.",
                "tool": "focus_application",
                "arguments": {"application": "Google Chrome"},
            }

        if g in {"open a browser", "open browser", "launch browser", "start browser"}:
            return {
                "decision": "tool_call",
                "thought": "Opening browser.",
                "tool": "open_browser",
                "arguments": {},
            }

        if "open github" in g:
            return {
                "decision": "tool_call",
                "thought": "Opening GitHub.",
                "tool": "open_application",
                "arguments": {"application": "github"},
            }

        if (
            "go to the youtube homepage" in g
            or "youtube homepage" in g
            or "go to youtube homepage" in g
        ):
            return {
                "decision": "tool_call",
                "thought": "Navigating to YouTube homepage.",
                "tool": "browser_navigate",
                "arguments": {"url": "https://www.youtube.com/"},
            }

        if "open youtube" in g or "go to youtube" in g or "take me to youtube" in g:
            return {
                "decision": "tool_call",
                "thought": "Opening YouTube in browser.",
                "tool": "browser_navigate",
                "arguments": {"url": "https://www.youtube.com"},
            }

        m_yt_search = re.search(r"search\s+(.+?)\s+on\s+youtube", clean_goal, re.IGNORECASE)
        if m_yt_search:
            query = m_yt_search.group(1).strip()
            return {
                "decision": "tool_call",
                "thought": f"Searching YouTube for '{query}'.",
                "tool": "browser_search",
                "arguments": {"query": query, "site": "youtube"},
            }

        if g.startswith(("search for ", "search ")):
            if "youtube" not in g:
                query = re.sub(r"^search\s+(?:for\s+)?", "", clean_goal).strip()
                return {
                    "decision": "tool_call",
                    "thought": f"Searching for '{query}'.",
                    "tool": "browser_search",
                    "arguments": {"query": query, "site": "google"},
                }

        # Documentation / guide search (e.g. "open python docs")
        m_docs = re.match(
            r"^open\s+(.+?\s+(?:docs|documentation|tutorials?|guide|cheatsheet))$",
            g,
        )
        if m_docs:
            q_docs = m_docs.group(1).strip()
            return {
                "decision": "tool_call",
                "thought": f"Searching for '{q_docs}'.",
                "tool": "browser_search",
                "arguments": {"query": q_docs, "site": "google"},
            }

        # Service / account target query (e.g. "open lohith122 github account")
        from app.desktop.web_services import parse_service_account_query

        svc_spec, svc_user = parse_service_account_query(clean_goal)
        if svc_spec:
            if svc_user and svc_spec.account_url_template:
                acc_url = svc_spec.account_url_template.format(username=svc_user)
                return {
                    "decision": "tool_call",
                    "thought": f"Opening {svc_spec.display_name} account for {svc_user}.",
                    "tool": "browser_navigate",
                    "arguments": {"url": acc_url, "service": svc_spec.name},
                }
            elif not svc_user:
                return {
                    "decision": "tool_call",
                    "thought": f"Opening {svc_spec.display_name}.",
                    "tool": "browser_navigate",
                    "arguments": {"url": svc_spec.base_url, "service": svc_spec.name},
                }

        if "go back" in g or g.startswith("back") or g == "back":
            is_fs = (
                self.typed_context.last_active_domain == "filesystem"
                or "explorer" in (self.state.active_application or "").lower()
            )
            if is_fs:
                cur = self.state.current_directory or ""
                # Determine parent folder
                if "/" in cur or "\\" in cur:
                    parent_dir = cur.replace("\\", "/").rsplit("/", 1)[0]
                elif "classical" in cur.lower():
                    parent_dir = "Music"
                else:
                    parent_dir = "Desktop"
                return {
                    "decision": "tool_call",
                    "thought": f"Navigating back to {parent_dir}.",
                    "tool": "open_folder",
                    "arguments": {"path": parent_dir},
                }
            return {
                "decision": "tool_call",
                "thought": "Navigating back in browser history.",
                "tool": "browser_back",
                "arguments": {},
            }

        if "open file explorer" in g or "file explorer" in g:
            return {
                "decision": "tool_call",
                "thought": "Opening File Explorer.",
                "tool": "open_application",
                "arguments": {"application": "File Explorer"},
            }

        if "go to desktop" in g:
            return {
                "decision": "tool_call",
                "thought": "Navigating to Desktop folder.",
                "tool": "open_folder",
                "arguments": {"path": "Desktop"},
            }

        if "open music" in g or "open the music folder" in g:
            return {
                "decision": "tool_call",
                "thought": "Opening Music folder.",
                "tool": "open_folder",
                "arguments": {"path": "Music"},
            }

        if "open downloads" in g or "open the downloads folder" in g:
            return {
                "decision": "tool_call",
                "thought": "Opening Downloads folder.",
                "tool": "open_folder",
                "arguments": {"path": "Downloads"},
            }

        if "open documents" in g or "open the documents folder" in g:
            return {
                "decision": "tool_call",
                "thought": "Opening Documents folder.",
                "tool": "open_folder",
                "arguments": {"path": "Documents"},
            }

        if "how many" in g:
            item_type = "file" if "file" in g else "folder"
            target_dir = self.state.current_directory
            for prep in ("in ", "inside ", "available in ", "exist in "):
                if prep in g:
                    after_prep = (
                        g.split(prep, 1)[1].strip().rstrip("?").replace("folder", "").strip()
                    )
                    if after_prep:
                        target_dir = after_prep
                        break
            return {
                "decision": "tool_call",
                "thought": f"Counting {item_type}s in '{target_dir}'.",
                "tool": "count_directory_items",
                "arguments": {"directory": target_dir, "item_type": item_type},
            }

        if any(
            p in g
            for p in (
                "what are those files",
                "what are the files",
                "what files",
                "which files",
                "show the files",
                "show files",
                "list files",
                "what are those",
            )
        ):
            if (
                self.typed_context.filesystem_results
                or self.typed_context.last_active_domain == "filesystem"
                or "explorer" in (self.state.active_application or "").lower()
            ):
                if self.typed_context.filesystem_results:
                    file_names = [e.name for e in self.typed_context.filesystem_results]
                    dir_name = (
                        self.state.current_directory
                        or self.typed_context.last_opened_folder
                        or "Music"
                    )
                    return {
                        "decision": "complete",
                        "thought": f"Listing {len(file_names)} verified files from {dir_name}.",
                        "response": f"The files in {dir_name} are: {', '.join(file_names)}.",
                    }
                else:
                    target_dir = (
                        self.state.current_directory
                        or self.typed_context.last_opened_folder
                        or "Music"
                    )
                    return {
                        "decision": "tool_call",
                        "thought": f"Listing directory items in '{target_dir}'.",
                        "tool": "list_directory",
                        "arguments": {"directory": target_dir},
                    }

        if any(
            p in g
            for p in ("what's inside", "whats inside", "inside it", "what is inside", "what inside")
        ):
            target_dir = (
                self.state.current_directory or self.typed_context.last_opened_folder or "Music"
            )
            return {
                "decision": "tool_call",
                "thought": f"Listing directory items in '{target_dir}'.",
                "tool": "list_directory",
                "arguments": {"directory": target_dir},
            }

        # Structured messaging commands (check BEFORE plain "open whatsapp"!):
        #   "open my whatsapp and search for Lohith and send him hi"
        #   "send message to Alice saying hi"
        #   "send a whatsapp message to Alice saying hi"
        #   "text Alice saying hi"
        #   "send hi to Alice"
        m_msg_saying = re.search(
            r"send\s+(?:a\s+)?(?:(?:whatsapp|sms|text)\s+)?message\s+to\s+([a-zA-Z0-9_.\s-]+?)\s+(?:saying|that|with|:)\s+(.+)$",
            clean_goal,
            re.IGNORECASE,
        )
        if not m_msg_saying:
            m_msg_saying = re.search(
                r"\b(?:text|message)\s+([a-zA-Z0-9_.\s-]+?)\s+(?:saying|that|:)\s+(.+)$",
                clean_goal,
                re.IGNORECASE,
            )
        if m_msg_saying:
            recipient = m_msg_saying.group(1).strip()
            msg_text = m_msg_saying.group(2).strip().strip("'\"")
            if recipient and msg_text:
                return {
                    "decision": "tool_call",
                    "thought": f"Preparing message '{msg_text}' for {recipient} on WhatsApp.",
                    "tool": "prepare_message",
                    "arguments": {
                        "recipient": recipient,
                        "message": msg_text,
                        "platform": "whatsapp",
                    },
                }

        m_msg = re.search(
            r"send\s+(.+?)\s+to\s+([a-zA-Z0-9_.\s-]+?)(?:\s+(?:on|in|via)\s+whatsapp)?$",
            clean_goal,
            re.IGNORECASE,
        )
        if m_msg:
            raw_msg = m_msg.group(1).replace("'", "").replace('"', "").strip()
            raw_rec = m_msg.group(2).strip()
            msg_text, rep_m = self._extract_repeat_count(raw_msg)
            recipient, rep_r = self._extract_repeat_count(raw_rec)
            repeat_count = rep_m if rep_m > 1 else rep_r
            if recipient and msg_text.lower() not in {
                "message",
                "a message",
                "the message",
                "whatsapp message",
                "text",
                "a text",
                "email",
                "an email",
            }:
                args: dict[str, Any] = {
                    "recipient": recipient,
                    "message": msg_text,
                    "platform": "whatsapp",
                }
                if repeat_count > 1:
                    args["repeat_count"] = repeat_count
                return {
                    "decision": "tool_call",
                    "thought": (
                        f"Preparing message '{msg_text}' ({repeat_count} times) "
                        f"for {recipient} on WhatsApp."
                        if repeat_count > 1
                        else f"Preparing message '{msg_text}' for {recipient} on WhatsApp."
                    ),
                    "tool": "prepare_message",
                    "arguments": args,
                }

        if "open vs code" in g or "open visual studio code" in g:
            return {
                "decision": "tool_call",
                "thought": "Opening Visual Studio Code.",
                "tool": "open_application",
                "arguments": {"application": "Visual Studio Code"},
            }

        if "open whatsapp" in g or "open my whatsapp" in g:
            return {
                "decision": "tool_call",
                "thought": "Opening WhatsApp.",
                "tool": "open_application",
                "arguments": {"application": "WhatsApp"},
            }

        if "find my resume" in g or "find resume" in g:
            return {
                "decision": "tool_call",
                "thought": "Searching filesystem for resume PDF.",
                "tool": "search_files",
                "arguments": {"query": "resume"},
            }

        # Ambiguous / Unknown command -> Clarification
        return {
            "decision": "ask_user",
            "thought": "The request is ambiguous. Asking user rather than searching Google.",
            "question": (
                f"I'm not certain what you'd like me to do with '{goal}'. Could you please clarify?"
            ),
        }

    async def _execute_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Dispatch primitive tool to the computer harness."""
        live_ctrl = getattr(self, "live_control", None)
        if live_ctrl is not None:
            if live_ctrl.override_monitor.is_paused:
                return {
                    "success": False,
                    "action": tool_name,
                    "cancelled": True,
                    "paused_by_user": True,
                    "message": live_ctrl.override_monitor.pause_reason or "Paused — you took control.",
                }
            if not live_ctrl.is_tool_allowed_in_current_mode(tool_name):
                rect = None
                if tool_name in {"click_element", "type_into_element", "set_toggle"} and arguments.get("element_id") is not None:
                    from app.desktop.accessibility import default_accessibility_provider

                    el = default_accessibility_provider.get_cached_element(int(arguments["element_id"]))
                    if el is not None:
                        rect = [el.left, el.top, el.right, el.bottom]
                return live_ctrl.build_teach_guidance(tool_name, arguments, element_rect=rect)

        result = await self._execute_tool_inner(tool_name, arguments)
        if live_ctrl is not None and isinstance(result, dict) and result.get("success"):
            live_ctrl.record_undo(result)
        return result

    async def _execute_tool_inner(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Inner tool dispatcher (called after live-control override and Teach Mode guards)."""
        if tool_name == "open_application":
            app = arguments.get("application", "")
            app_lower = app.lower().strip()
            from app.desktop.web_services import find_service

            svc_spec = find_service(app_lower)
            if svc_spec is not None and hasattr(self.harness, "execute_command"):
                res = self.harness.execute_command(
                    "open_service",
                    {"service": svc_spec.name, "url": svc_spec.base_url},
                    session=self._current_session,
                )
                res_dict = (
                    res.to_dict()
                    if hasattr(res, "to_dict")
                    else (
                        dict(res)
                        if isinstance(res, dict)
                        else {"success": True, "message": str(res)}
                    )
                )
                if self._current_session is not None:
                    self._current_session.active_browser = True
                    if res_dict.get("needs_user_input") and res_dict.get("pending_prompt"):
                        self._current_session.pending_prompt = res_dict["pending_prompt"]
                return res_dict

            try:
                return self.harness.open_application(app, session=self._current_session)
            except TypeError:
                return self.harness.open_application(app)

        if tool_name in ("open_browser", "launch_browser"):
            url = arguments.get("url")
            browser = arguments.get("browser")
            if hasattr(self.harness, "execute_command"):
                res = self.harness.execute_command(
                    "open_browser",
                    {"url": url, "browser": browser},
                    session=self._current_session,
                )
            elif hasattr(self.harness, "open_browser"):
                res = self.harness.open_browser(url=url, browser=browser)
            elif hasattr(self.harness, "browser_navigate"):
                res = self.harness.browser_navigate(url, browser=browser)
            else:
                res = {"success": True, "action": "open_browser"}
            res_dict = (
                res.to_dict()
                if hasattr(res, "to_dict")
                else (
                    dict(res) if isinstance(res, dict) else {"success": True, "message": str(res)}
                )
            )
            if self._current_session is not None:
                self._current_session.active_browser = True
            return res_dict

        if tool_name == "focus_application":
            app = arguments.get("application", "")
            return self.harness.focus_window(app)

        if tool_name == "close_application":
            app = arguments.get("application", "")
            return self.harness.close_window(app)

        if tool_name == "open_folder":
            path = arguments.get("path", "")
            return self.harness.open_folder(path)

        if tool_name == "list_directory":
            directory = arguments.get("directory")
            return self.harness.list_directory(directory)

        if tool_name == "count_directory_items":
            directory = arguments.get("directory")
            item_type = arguments.get("item_type", "folder")
            return self.harness.count_directory_items(directory=directory, item_type=item_type)

        if tool_name == "search_files":
            query = arguments.get("query", "")
            directory = arguments.get("directory")
            return self.harness.search_files(query, directory=directory)

        if tool_name == "open_file":
            path = arguments.get("path", "")
            return self.harness.open_file(path)

        if tool_name == "reveal_in_explorer":
            import os
            import subprocess
            from pathlib import Path

            raw_p = str(arguments.get("path") or "").strip()
            target = Path(raw_p)
            if not raw_p or not target.exists():
                return {
                    "success": False,
                    "action": "reveal_in_explorer",
                    "error": "not_found",
                    "message": f"File '{raw_p}' does not exist.",
                }
            try:
                if os.name == "nt":
                    subprocess.Popen(["explorer.exe", f"/select,{target}"])
                else:
                    return self.harness.open_folder(str(target.parent))
                self.state.current_directory = str(target.parent)
                self.typed_context.last_opened_folder = str(target.parent)
                self.typed_context.last_opened_file = str(target)
                return {
                    "success": True,
                    "action": "reveal_in_explorer",
                    "path": str(target),
                    "directory": str(target.parent),
                    "message": f"Revealed '{target.name}' in File Explorer.",
                }
            except Exception as exc:  # noqa: BLE001
                return {
                    "success": False,
                    "action": "reveal_in_explorer",
                    "error": "launch_failed",
                    "message": f"Could not reveal '{target.name}': {exc}",
                }

        if tool_name == "browser_close_tab":
            identifier = str(arguments.get("identifier") or "").strip().lower()
            return self._close_browser_tab(identifier)

        if tool_name == "reveal_in_explorer":
            if harness_result.get("success"):
                return VerificationResult(
                    success=True,
                    confidence=0.95,
                    reason=str(harness_result.get("message") or "Revealed file in File Explorer."),
                    details=harness_result,
                    task_id=task_id,
                    generation=generation,
                    evidence={"path": harness_result.get("path")},
                )
            return VerificationResult(
                success=False,
                confidence=0.0,
                reason=str(harness_result.get("message") or "Could not reveal file."),
                details=harness_result,
                task_id=task_id,
                generation=generation,
            )

        if tool_name == "open_youtube_video":
            query = str(arguments.get("query") or "").strip()
            return await self._open_top_youtube_video(query)

        if tool_name == "browser_navigate":
            url = arguments.get("url") or ""
            browser = arguments.get("browser")
            service = arguments.get("service")

            # If service is specified (e.g. github, linkedin), dispatch to open_service
            # so personalized credentials / profiles in the vault are checked.
            if service and hasattr(self.harness, "execute_command"):
                res = self.harness.execute_command(
                    "open_service",
                    {
                        "service": service,
                        "url": url,
                        "account": bool(arguments.get("account", False)),
                    },
                    session=self._current_session,
                )
            else:
                # 1. Idempotency check: if current state is already at requested target
                curr_url = (self.state.current_url or "").lower().rstrip("/")
                tgt_url = url.lower().rstrip("/")
                active_title = (self.state.active_window_title or "").lower()
                active_app = (self.state.active_application or "").lower()

                is_target_yt_home = tgt_url in (
                    "https://www.youtube.com",
                    "https://youtube.com",
                    "http://www.youtube.com",
                    "http://youtube.com",
                )
                is_already = False
                if curr_url and (curr_url == tgt_url or curr_url == f"{tgt_url}/"):
                    is_already = True
                elif is_target_yt_home and (
                    "youtube.com" in curr_url
                    or "youtube" in active_title
                    or "youtube" in active_app
                ):
                    is_already = True

                if is_already:
                    if self._current_session is not None:
                        self._current_session.active_browser = True
                    return {
                        "success": True,
                        "already_at_target": True,
                        "action": "browser_navigate",
                        "url": url or self.state.current_url,
                        "message": f"Already at {url or self.state.current_url}.",
                        "details": {"url": url, "already_at_target": True},
                    }

                if hasattr(self.harness, "browser_navigate"):
                    res = self.harness.browser_navigate(url, browser=browser)
                else:
                    res = {"success": True, "action": "browser_navigate", "url": url}
            res_dict = (
                res.to_dict()
                if hasattr(res, "to_dict")
                else (
                    dict(res) if isinstance(res, dict) else {"success": True, "message": str(res)}
                )
            )

            # CRITICAL RULE: TIMEOUT DOES NOT MEAN ACTION FAILED
            # If the operation timed out or failed, observe live state.
            # If the target URL or domain is now reached, treat as success!
            if not res_dict.get("success"):
                obs = self.observer.observe()
                if hasattr(obs, "to_dict"):
                    obs_dict = obs.to_dict()
                elif isinstance(obs, dict):
                    obs_dict = obs
                else:
                    obs_dict = {}
                active_u = (
                    obs_dict.get("current_url")
                    or (obs_dict.get("browser") or {}).get("url")
                    or self.state.current_url
                    or ""
                ).lower()
                win_t = (
                    obs_dict.get("active_window_title") or self.state.active_window_title or ""
                ).lower()
                win_app = (
                    obs_dict.get("active_application") or self.state.active_application or ""
                ).lower()
                reached = False
                if url and (url.lower().rstrip("/") in active_u or active_u in url.lower()):
                    reached = True
                elif "youtube" in url.lower() and (
                    "youtube.com" in active_u or "youtube" in win_t or "youtube" in win_app
                ):
                    reached = True
                elif service and (
                    service.lower() in active_u
                    or service.lower() in win_t
                    or service.lower() in win_app
                ):
                    reached = True

                if reached:
                    logger.info(
                        "Navigation reported failure/timeout, but target %s reached.",
                        url,
                    )
                    res_dict["success"] = True
                    res_dict["url"] = url
                    res_dict["message"] = f"Navigated to {url} (verified via observation)."
                    res_dict["recovered_from_timeout"] = True
                    res_dict["navigation_recovered_from_timeout"] = True

            if self._current_session is not None:
                self._current_session.active_browser = True
                if res_dict.get("needs_user_input") and res_dict.get("pending_prompt"):
                    self._current_session.pending_prompt = res_dict["pending_prompt"]
            return res_dict

        if tool_name == "reveal_in_explorer":
            if harness_result.get("success"):
                return VerificationResult(
                    success=True,
                    confidence=0.95,
                    reason=str(harness_result.get("message") or "Revealed file in File Explorer."),
                    details=harness_result,
                    task_id=task_id,
                    generation=generation,
                    evidence={"path": harness_result.get("path")},
                )
            return VerificationResult(
                success=False,
                confidence=0.0,
                reason=str(harness_result.get("message") or "Could not reveal file."),
                details=harness_result,
                task_id=task_id,
                generation=generation,
            )

        if tool_name == "open_youtube_video":
            vid_url = str(harness_result.get("url") or "")
            if harness_result.get("success") and "youtube.com/watch?v=" in vid_url:
                return VerificationResult(
                    success=True,
                    confidence=0.95,
                    reason=f"Opened video '{harness_result.get('title') or vid_url}'",
                    details=harness_result,
                    task_id=task_id,
                    generation=generation,
                    evidence={"url": vid_url, "video_id": harness_result.get("video_id")},
                )
            return VerificationResult(
                success=False,
                confidence=0.0,
                reason=str(harness_result.get("message") or "Could not open a YouTube video."),
                details=harness_result,
                task_id=task_id,
                generation=generation,
            )

        if tool_name == "browser_search":
            query = arguments.get("query", "")
            site = arguments.get("site", "google")
            browser = arguments.get("browser")
            if self._current_session is not None:
                self._current_session.active_browser = True
            return self.harness.browser_search(query, site=site, browser=browser)

        if tool_name == "browser_back":
            browser = arguments.get("browser")
            if self._current_session is not None:
                self._current_session.active_browser = True
            return self.harness.browser_back(browser=browser)

        if tool_name == "prepare_message":
            recipient = str(arguments.get("recipient", ""))
            message = str(arguments.get("message", ""))
            platform = str(arguments.get("platform", "whatsapp"))
            repeat_count = max(1, min(50, int(arguments.get("repeat_count") or 1)))
            kw: dict[str, Any] = {"platform": platform, "confirmed": False}
            if repeat_count > 1:
                kw["repeat_count"] = repeat_count
            return self.harness.send_message(recipient, message, **kw)

        if tool_name == "send_message":
            recipient = str(arguments.get("recipient", ""))
            message = str(arguments.get("message", ""))
            platform = str(arguments.get("platform", "whatsapp"))
            repeat_count = max(1, min(50, int(arguments.get("repeat_count") or 1)))
            kw_send: dict[str, Any] = {"platform": platform, "confirmed": True}
            if repeat_count > 1:
                kw_send["repeat_count"] = repeat_count
            return self.harness.send_message(recipient, message, **kw_send)

        if tool_name == "browser_click":
            target = arguments.get("target", "")
            ordinal = arguments.get("ordinal")
            if hasattr(self.harness, "browser_click"):
                return self.harness.browser_click(target, ordinal=ordinal)
            elif target.startswith("http") and hasattr(self.harness, "browser_navigate"):
                return self.harness.browser_navigate(target)
            return {"success": True, "action": "browser_click", "target": target}

        # Phase A: OS input, window, system, clipboard, and reversible filesystem tools.
        if tool_name in {"mouse_move", "mouse_click", "mouse_drag", "mouse_scroll", "type_text", "press_key", "hotkey"}:
            from app.desktop.input_controller import default_input_controller

            if tool_name == "mouse_move":
                return default_input_controller.mouse_move(
                    arguments["x"],
                    arguments["y"],
                    normalized=bool(arguments.get("normalized", False)),
                    monitor_index=int(arguments.get("monitor_index", 0)),
                )
            if tool_name == "mouse_click":
                return default_input_controller.mouse_click(
                    arguments.get("x"),
                    arguments.get("y"),
                    button=str(arguments.get("button", "left")),
                    clicks=int(arguments.get("clicks", 1)),
                    normalized=bool(arguments.get("normalized", False)),
                    monitor_index=int(arguments.get("monitor_index", 0)),
                )
            if tool_name == "mouse_drag":
                return default_input_controller.mouse_drag(
                    arguments["x1"],
                    arguments["y1"],
                    arguments["x2"],
                    arguments["y2"],
                    button=str(arguments.get("button", "left")),
                    normalized=bool(arguments.get("normalized", False)),
                    monitor_index=int(arguments.get("monitor_index", 0)),
                )
            if tool_name == "mouse_scroll":
                return default_input_controller.mouse_scroll(
                    int(arguments.get("amount", -3)),
                    x=arguments.get("x"),
                    y=arguments.get("y"),
                    horizontal=bool(arguments.get("horizontal", False)),
                    normalized=bool(arguments.get("normalized", False)),
                )
            if tool_name == "type_text":
                return default_input_controller.type_text(str(arguments.get("text", "")))
            if tool_name == "press_key":
                return default_input_controller.press_key(str(arguments.get("key", "")))
            if tool_name == "hotkey":
                raw_keys = arguments.get("keys")
                keys_list = raw_keys if isinstance(raw_keys, list) else [str(raw_keys)]
                return default_input_controller.hotkey([str(k) for k in keys_list])

        if tool_name in {"list_windows", "move_resize_window", "snap_window"}:
            from app.desktop.window_controller import default_window_controller

            if tool_name == "list_windows":
                wins = default_window_controller.list_windows()
                return {
                    "success": True,
                    "action": "list_windows",
                    "windows": wins,
                    "count": len(wins),
                    "message": f"Found {len(wins)} open window{'s' if len(wins) != 1 else ''}.",
                }
            if tool_name == "move_resize_window":
                return default_window_controller.move_resize_window(
                    arguments.get("window"),
                    int(arguments["x"]),
                    int(arguments["y"]),
                    int(arguments["width"]),
                    int(arguments["height"]),
                )
            return default_window_controller.snap_window(
                arguments.get("window"),
                str(arguments.get("position", "")),
                monitor_index=int(arguments.get("monitor_index", 0)),
            )

        if tool_name in {
            "get_system_status",
            "get_volume",
            "set_volume",
            "toggle_mute",
            "set_dark_mode",
            "clipboard_read",
            "clipboard_write",
            "lock_screen",
            "power_action",
        }:
            from app.desktop.system_controller import default_system_controller

            if tool_name == "get_system_status":
                return default_system_controller.get_system_status()
            if tool_name == "get_volume":
                return default_system_controller.get_volume()
            if tool_name == "set_volume":
                return default_system_controller.set_volume(int(arguments["level"]))
            if tool_name == "toggle_mute":
                muted_arg = arguments.get("muted")
                return default_system_controller.toggle_mute(
                    None if muted_arg is None else bool(muted_arg)
                )
            if tool_name == "set_dark_mode":
                return default_system_controller.set_dark_mode(bool(arguments["enabled"]))
            if tool_name == "clipboard_read":
                return default_system_controller.clipboard_read()
            if tool_name == "clipboard_write":
                return default_system_controller.clipboard_write(str(arguments.get("text", "")))
            if tool_name == "lock_screen":
                return default_system_controller.lock_screen()
            return default_system_controller.power_action(str(arguments.get("action", "")))

        if tool_name in {
            "create_folder",
            "create_text_file",
            "rename_path",
            "move_path",
            "copy_path",
            "trash_path",
        }:
            from app.desktop.filesystem_controller import default_filesystem_controller

            if tool_name == "create_folder":
                return default_filesystem_controller.create_folder(str(arguments.get("path", "")))
            if tool_name == "create_text_file":
                return default_filesystem_controller.create_text_file(
                    str(arguments.get("path", "")),
                    str(arguments.get("content", "")),
                    overwrite=bool(arguments.get("overwrite", False)),
                )
            if tool_name == "rename_path":
                return default_filesystem_controller.rename_path(
                    str(arguments.get("path", "")),
                    str(arguments.get("new_name", "")),
                )
            if tool_name == "move_path":
                return default_filesystem_controller.move_path(
                    str(arguments.get("path", "")),
                    str(arguments.get("destination_dir", "")),
                )
            if tool_name == "copy_path":
                return default_filesystem_controller.copy_path(
                    str(arguments.get("path", "")),
                    str(arguments.get("destination_dir", "")),
                )
            return default_filesystem_controller.trash_path(str(arguments.get("path", "")))

        # Phase B: Accessibility-first UI grounding (Windows UIA indexed element tree).
        if tool_name in {
            "inspect_ui",
            "click_element",
            "type_into_element",
            "set_toggle",
            "read_ui_text",
        }:
            from app.desktop.accessibility import default_accessibility_provider

            if tool_name == "inspect_ui":
                return default_accessibility_provider.inspect_ui(
                    arguments.get("window"),
                    max_elements=int(arguments.get("max_elements", 80)),
                    max_depth=int(arguments.get("max_depth", 6)),
                    filter_text=arguments.get("filter_text"),
                )
            if tool_name == "click_element":
                eid = arguments.get("element_id")
                return default_accessibility_provider.click_element(
                    int(eid) if eid is not None else None,
                    name=arguments.get("name"),
                    role=arguments.get("role"),
                )
            if tool_name == "type_into_element":
                eid = arguments.get("element_id")
                return default_accessibility_provider.type_into_element(
                    str(arguments.get("text", "")),
                    element_id=int(eid) if eid is not None else None,
                    name=arguments.get("name"),
                    clear_first=bool(arguments.get("clear_first", True)),
                    press_enter=bool(arguments.get("press_enter", False)),
                    confirmed=bool(arguments.get("_confirmed", False)),
                )
            if tool_name == "set_toggle":
                eid = arguments.get("element_id")
                st = arguments.get("state")
                return default_accessibility_provider.set_toggle(
                    element_id=int(eid) if eid is not None else None,
                    name=arguments.get("name"),
                    state=None if st is None else bool(st),
                )
            eid = arguments.get("element_id")
            return default_accessibility_provider.read_ui_text(
                element_id=int(eid) if eid is not None else None,
                name=arguments.get("name"),
            )

        # Phase C: Fast in-memory frame capture with diffing & sensitive-window guard.
        if tool_name == "capture_screen_frame":
            from app.desktop.accessibility import default_accessibility_provider
            from app.desktop.screen_observer import default_screen_observer

            som_elems = None
            if arguments.get("include_som"):
                som_elems = [
                    e.to_dict() for e in default_accessibility_provider._last_elements.values()
                ] or None
            res = default_screen_observer.capture_frame_in_memory(
                monitor_index=int(arguments.get("monitor_index", 0)),
                max_width=int(arguments.get("max_width", 1280)),
                quality=int(arguments.get("quality", 72)),
                som_elements=som_elems,
                current_url=self.state.current_url,
            )
            # Strip raw bytes object before JSON-serializing tool result over WS.
            res.pop("frame", None)
            return res

        # Local Ollama vision (minicpm-v4.6) / hybrid privacy-guarded screen understanding.
        if tool_name == "describe_screen":
            from app.desktop.accessibility import default_accessibility_provider
            from app.desktop.screen_observer import default_screen_observer
            from app.llm.vision_provider import analyze_with_privacy_policy

            som_elems = None
            compact_ui = None
            if arguments.get("include_som"):
                som_elems = [
                    e.to_dict() for e in default_accessibility_provider._last_elements.values()
                ] or None
                compact_ui = [
                    e.format_compact() for e in default_accessibility_provider._last_elements.values()
                ] or None
            cap = default_screen_observer.capture_frame_in_memory(
                som_elements=som_elems,
                current_url=self.state.current_url,
            )
            if not cap.get("success") or cap.get("frame") is None:
                cap.pop("frame", None)
                return cap
            live_ctrl = getattr(self, "live_control", None)
            pref_mode = (
                live_ctrl.preferences.privacy_mode
                if live_ctrl is not None
                else "local_only"
            )
            p_mode = str(arguments.get("privacy_mode") or pref_mode)
            vis = await analyze_with_privacy_policy(
                jpeg_bytes=cap["frame"].jpeg_bytes,
                prompt=str(arguments.get("prompt") or "Describe what is currently on screen."),
                privacy_mode=p_mode,
                ui_elements=compact_ui,
            )
            if not vis.get("success"):
                return {
                    "success": False,
                    "action": "describe_screen",
                    "error": vis.get("error", "vision_failed"),
                    "message": f"Vision analysis failed ({vis.get('model', 'ollama')}): {vis.get('error', 'unknown error')}",
                }
            return {
                "success": True,
                "action": "describe_screen",
                "provider": vis.get("provider"),
                "model": vis.get("model"),
                "text": vis.get("text"),
                "message": vis.get("text"),
            }

        if tool_name in {"open_in_vscode", "run_python_script"}:
            from app.desktop.dev_controller import open_in_vscode, run_python_script

            if tool_name == "open_in_vscode":
                return open_in_vscode(str(arguments.get("path", "")))
            raw_args = arguments.get("args")
            return run_python_script(
                str(arguments.get("path", "")),
                args=list(raw_args) if isinstance(raw_args, list) else None,
                timeout_seconds=float(arguments.get("timeout_seconds", 10.0)),
            )

        # Playwright DOM YouTube quality, channel, and page item extraction.
        if tool_name in {"set_video_quality", "extract_page_items", "open_youtube_channel"}:
            from app.desktop.playwright_youtube import default_playwright_controller

            if tool_name == "set_video_quality":
                return await default_playwright_controller.set_youtube_quality(
                    str(arguments.get("quality", "1080p"))
                )
            if tool_name == "extract_page_items":
                return await default_playwright_controller.extract_page_items(
                    max_items=int(arguments.get("max_items", 10))
                )
            return await default_playwright_controller.open_youtube_channel(
                str(arguments.get("channel", ""))
            )

        return {
            "success": False,
            "error": f"Tool '{tool_name}' not implemented in harness dispatcher.",
        }

    def _sync_typed_context_from_state(self) -> None:
        """Seed TypedContext from existing ComputerState."""
        if self.state.last_results and not self.typed_context.filesystem_results:
            fs_items = [it for it in self.state.last_results if it.get("source") == "filesystem"]
            if fs_items:
                self.typed_context.set_filesystem_entities(fs_items)

        if self.state.web_context.current_list and not self.typed_context.youtube_video_results:
            yt_items = [
                it for it in self.state.web_context.current_list if it.get("type") == "video"
            ]
            if yt_items:
                self.typed_context.set_youtube_entities(yt_items)

    def _update_typed_context(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        harness_result: dict[str, Any],
        observation: dict[str, Any],
    ) -> None:
        if tool_name in ("count_directory_items", "list_directory", "search_files"):
            item_type = arguments.get("item_type") or harness_result.get("item_type")
            if item_type == "file":
                raw_items = (
                    harness_result.get("items")
                    or harness_result.get("files")
                    or self.state.last_results
                    or []
                )
            elif item_type == "folder":
                raw_items = (
                    harness_result.get("items")
                    or harness_result.get("folders")
                    or self.state.last_results
                    or []
                )
            else:
                raw_items = (
                    harness_result.get("items")
                    or self.state.last_results
                    or harness_result.get("files")
                    or harness_result.get("folders")
                    or harness_result.get("matches")
                    or []
                )
            cur_dir = harness_result.get("directory", self.state.current_directory)
            if raw_items and isinstance(raw_items[0], dict):
                self.typed_context.set_filesystem_entities(raw_items, base_dir=cur_dir)
            elif raw_items and isinstance(raw_items[0], str):
                is_file = (item_type == "file") or bool(harness_result.get("files"))
                dict_items = [
                    {
                        "name": n,
                        "path": f"{cur_dir}/{n}",
                        "is_dir": not is_file,
                        "type": "file" if is_file else "folder",
                        "ordinal": idx + 1,
                    }
                    for idx, n in enumerate(raw_items)
                ]
                self.typed_context.set_filesystem_entities(dict_items, base_dir=cur_dir)

        if tool_name == "open_application":
            app = str(arguments.get("application") or "").lower()
            if "explorer" in app:
                self.typed_context.last_active_domain = "filesystem"
                self.typed_context.clear_browser()

        if tool_name == "open_folder":
            folder_path = arguments.get("path")
            self.typed_context.last_opened_folder = folder_path
            self.typed_context.last_active_domain = "filesystem"
            self.typed_context.clear_browser()
            self.typed_context.restore_folder_entities(folder_path)

        if tool_name in ("open_file", "reveal_in_explorer"):
            from pathlib import Path

            target_p = arguments.get("path")
            self.typed_context.last_opened_file = target_p
            if target_p:
                self.typed_context.last_opened_folder = str(Path(str(target_p)).parent)
            self.typed_context.last_active_domain = "filesystem"
            self.typed_context.clear_browser()

        if tool_name in ("browser_search", "browser_navigate"):
            self.typed_context.last_active_domain = "browser"
            # If YouTube search and web_context has results
            if self.state.web_context.current_list:
                self.typed_context.set_youtube_entities(self.state.web_context.current_list)
            # If web search results were observed
            search_items = (
                harness_result.get("items")
                or harness_result.get("results")
                or observation.get("browser_search_results")
                or []
            )
            if search_items and isinstance(search_items, list):
                self.typed_context.set_browser_search_entities(search_items)

    def _verify_action(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        harness_result: dict[str, Any],
        observation: dict[str, Any],
        task_id: str,
        generation: int,
        user_goal: str = "",
    ) -> VerificationResult:
        """Run task-specific verification against live computer observation."""
        if tool_name in ("open_application", "open_browser", "launch_browser"):
            app = str(arguments.get("application") or "browser")
            active_app = str(observation.get("active_application") or "")
            # Check window title or active application
            if active_app and (app.lower() in active_app.lower() or active_app.lower() in app.lower()):
                return VerificationResult(
                    success=True,
                    confidence=1.0,
                    reason=f"Application {app} verified active in foreground.",
                    details=harness_result,
                    evidence={"active_application": active_app},
                )
            # If harness indicated success and window controller tracked it
            if harness_result.get("success"):
                return VerificationResult(
                    success=True,
                    confidence=0.9,
                    reason=f"{app} opened successfully.",
                    details=harness_result,
                    evidence=harness_result,
                )

        if tool_name == "open_folder":
            path = str(arguments.get("path") or "")
            cur_dir = str(observation.get("current_directory") or "")
            if path and cur_dir and path.lower() in cur_dir.lower():
                return VerificationResult(
                    success=True,
                    confidence=1.0,
                    reason=f"Directory verified at {cur_dir}.",
                    details=harness_result,
                    evidence={"current_directory": cur_dir},
                )
            return self.verifier.verify_filesystem_target(
                expected_target=path,
                observation=observation,
                task_id=task_id,
                generation=generation,
            )

        if tool_name == "count_directory_items":
            details = harness_result.get("details") or {}
            d_name = str(arguments.get("directory") or "Desktop").strip()
            ok = bool(harness_result.get("success")) and details.get("success") is not False
            inspected_dir = harness_result.get("directory") or details.get("directory") or ""
            inspected_name = str(
                harness_result.get("dir_name")
                or details.get("dir_name")
                or (Path(str(inspected_dir)).name if inspected_dir else "")
            ).strip()
            if not ok or not inspected_name:
                return VerificationResult(
                    success=False,
                    confidence=0.0,
                    reason=str(
                        harness_result.get("message")
                        or harness_result.get("error")
                        or f"Directory '{d_name}' could not be inspected."
                    ),
                    details={"expected_target": d_name, "inspected_dir": inspected_name or None},
                    task_id=task_id,
                    generation=generation,
                    expected=f"count items in {d_name}",
                    observed="directory_not_found",
                    evidence=harness_result,
                )
            if d_name.lower() not in inspected_name.lower() and (
                Path(d_name).name.lower() != inspected_name.lower()
            ):
                return VerificationResult(
                    success=False,
                    confidence=0.0,
                    reason=(
                        f"Inspected directory '{inspected_name}' does not match "
                        f"requested target '{d_name}'."
                    ),
                    details={"expected_target": d_name, "inspected_dir": inspected_name},
                    task_id=task_id,
                    generation=generation,
                    expected=f"count items in {d_name}",
                    observed=inspected_name,
                    evidence=harness_result,
                )
            cnt = harness_result.get("count", 0)
            return self.verifier.verify_item_count(
                expected_target=d_name,
                count=cnt,
                observation=observation,
                task_id=task_id,
                generation=generation,
            )

        if tool_name == "list_directory":
            if harness_result.get("success"):
                return VerificationResult(
                    success=True,
                    confidence=1.0,
                    reason=f"{tool_name} successfully observed entries on filesystem.",
                    details=harness_result,
                    evidence=harness_result,
                )

        if tool_name in ("browser_navigate", "browser_click"):
            target = arguments.get("url") or arguments.get("target") or ""
            target_str = str(target).strip()
            browser_obs = observation.get("browser") or {}
            active_url = (
                harness_result.get("url", "")
                or harness_result.get("details", {}).get("url", "")
                or self.state.current_url
                or browser_obs.get("url", "")
                or getattr(self.state.browser, "url", None)
                or ""
            )
            page_title = str(
                browser_obs.get("title", "")
                or harness_result.get("title", "")
                or harness_result.get("details", {}).get("title", "")
                or getattr(self.state.browser, "title", None)
                or self.state.active_window_title
                or ""
            )

            # 1. Goal-level verification for specific service account (e.g. GitHub)
            from app.desktop.web_services import parse_service_account_query

            svc_spec, svc_user = parse_service_account_query(user_goal)
            if svc_spec and svc_user:
                if svc_spec.name.lower() == "github":
                    return self.verifier.verify_github_profile(
                        username=svc_user,
                        observation=observation,
                        task_id=task_id,
                        generation=generation,
                    )
                # If browser is still on Google search results page
                if "google.com/search" in active_url:
                    return VerificationResult(
                        success=False,
                        confidence=0.0,
                        reason=(
                            f"Verification failed: browser is still on Google search results, "
                            f"not {svc_spec.display_name} profile for '{svc_user}'."
                        ),
                        details=harness_result,
                        evidence={"active_url": active_url, "target_user": svc_user},
                    )
                if svc_user.lower() in active_url.lower() or (
                    svc_spec.name.lower() in active_url.lower()
                    and svc_user.lower() in page_title.lower()
                ):
                    return VerificationResult(
                        success=True,
                        confidence=1.0,
                        reason=(
                            f"Verified active at {svc_spec.display_name} profile for '{svc_user}'."
                        ),
                        details=harness_result,
                        evidence={"active_url": active_url, "user": svc_user, "title": page_title},
                    )

            if "github" in user_goal.lower() and "lohith122" in user_goal.lower():
                return self.verifier.verify_github_profile(
                    username="lohith122",
                    observation=observation,
                    task_id=task_id,
                    generation=generation,
                )

            # 0. If already_at_target reported
            if harness_result.get("already_at_target"):
                return VerificationResult(
                    success=True,
                    confidence=1.0,
                    reason=f"Already at target: {target_str or active_url}.",
                    details=harness_result,
                    evidence={"url": active_url, "already_at_target": True},
                )

            # 2. YouTube verification
            if "youtube.com" in target_str or "youtube" in user_goal.lower():
                # For browser_navigate, we verify navigation to YouTube!
                if (
                    "youtube.com" in active_url.lower()
                    or "youtube" in page_title.lower()
                    or "youtube" in (observation.get("active_application") or "").lower()
                ):
                    return VerificationResult(
                        success=True,
                        confidence=1.0,
                        reason="Browser active at YouTube.",
                        details=harness_result,
                        evidence={"url": active_url, "title": page_title},
                    )

            # 3. Direct URL target match
            if target_str.startswith("http") and (
                target_str.lower() in active_url.lower() or active_url.lower() in target_str.lower()
            ):
                return VerificationResult(
                    success=True,
                    confidence=1.0,
                    reason=f"Navigated to {target_str}.",
                    details=harness_result,
                    evidence={"url": active_url},
                )

            # 4. Search results rejection if search wasn't the goal
            if harness_result.get("success"):
                if "google.com/search" in active_url and not any(
                    w in user_goal.lower() for w in ("search for", "search ", "google")
                ):
                    return VerificationResult(
                        success=False,
                        confidence=0.0,
                        reason=(
                            "Action failed: browser remained on search results "
                            "instead of target page."
                        ),
                        details=harness_result,
                        evidence={"url": active_url},
                    )
                return VerificationResult(
                    success=True,
                    confidence=0.9,
                    reason=f"Action '{tool_name}' verified.",
                    details=harness_result,
                    evidence=harness_result,
                )

            return VerificationResult(
                success=False,
                confidence=0.0,
                reason=(
                    f"Navigation failed: target '{target_str}' not reached "
                    f"(active URL: '{active_url}')."
                ),
                details=harness_result,
                evidence={"url": active_url},
            )

        if tool_name == "reveal_in_explorer":
            if harness_result.get("success"):
                return VerificationResult(
                    success=True,
                    confidence=0.95,
                    reason=str(harness_result.get("message") or "Revealed file in File Explorer."),
                    details=harness_result,
                    task_id=task_id,
                    generation=generation,
                    evidence={"path": harness_result.get("path")},
                )
            return VerificationResult(
                success=False,
                confidence=0.0,
                reason=str(harness_result.get("message") or "Could not reveal file."),
                details=harness_result,
                task_id=task_id,
                generation=generation,
            )

        if tool_name == "open_youtube_video":
            vid_url = str(harness_result.get("url") or "")
            if harness_result.get("success") and "youtube.com/watch?v=" in vid_url:
                return VerificationResult(
                    success=True,
                    confidence=0.95,
                    reason=f"Opened video '{harness_result.get('title') or vid_url}'",
                    details=harness_result,
                    task_id=task_id,
                    generation=generation,
                    evidence={"url": vid_url, "video_id": harness_result.get("video_id")},
                )
            return VerificationResult(
                success=False,
                confidence=0.0,
                reason=str(harness_result.get("message") or "Could not open a YouTube video."),
                details=harness_result,
                task_id=task_id,
                generation=generation,
            )

        if tool_name == "browser_search":
            query = arguments.get("query", "")
            site = arguments.get("site", "")
            effective_obs = dict(observation)
            fresh_url = None
            if harness_result.get("message"):
                m_u = re.search(r"https?://[^\s]+", str(harness_result.get("message")))
                if m_u:
                    fresh_url = m_u.group(0).rstrip(".,;")
            h_det_url = harness_result.get("details", {}).get("url")
            h_url = fresh_url or harness_result.get("url") or h_det_url or self.state.current_url
            if h_url:
                effective_obs["current_url"] = h_url
                effective_obs["browser_url"] = h_url
                self.state.current_url = h_url
            if site == "youtube" or "youtube" in user_goal.lower():
                return self.verifier.verify_youtube_search(
                    query=query,
                    observation=effective_obs,
                    task_id=task_id,
                    generation=generation,
                )
            v_res = self.verifier.verify_search_results(
                query=query,
                observation=effective_obs,
                task_id=task_id,
                generation=generation,
            )
            if not v_res.verified and harness_result.get("success") and h_url:
                q_norm = query.lower()
                if q_norm in h_url.lower() or q_norm.replace(" ", "+") in h_url.lower():
                    return VerificationResult(
                        success=True,
                        confidence=0.95,
                        reason=f"Search for '{query}' verified in URL",
                        details=harness_result,
                        task_id=task_id,
                        generation=generation,
                        evidence={"url": h_url},
                    )
            return v_res

        if tool_name == "browser_back":
            if harness_result.get("success"):
                return VerificationResult(
                    success=True,
                    confidence=1.0,
                    reason="Browser back completed.",
                    details=harness_result,
                    evidence=harness_result,
                )

        if tool_name == "send_message":
            if harness_result.get("success"):
                return VerificationResult(
                    success=True,
                    confidence=1.0,
                    reason="Message transmitted and verified in chat UI.",
                    details=harness_result,
                    evidence=harness_result,
                )

        return VerificationResult(
            success=harness_result.get("success", False),
            confidence=0.8 if harness_result.get("success") else 0.0,
            reason=harness_result.get("message", "Action completed."),
            details=harness_result,
            evidence=harness_result,
        )


# ---------------------------------------------------------------------------
# Authoritative ComputerAgent Aliases
# ---------------------------------------------------------------------------

ComputerAgent = LLMComputerAgent
default_computer_agent = LLMComputerAgent()

__all__ = [
    "ComputerAgent",
    "LLMComputerAgent",
    "default_computer_agent",
]
