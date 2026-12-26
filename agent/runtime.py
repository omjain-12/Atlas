"""Shared turn runtime for conversation, memory and MainAgent execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from contextlib import contextmanager, nullcontext
import json
import os
import re
import time
from typing import Any, Optional

from memory.extraction import deterministic_parse_controls_and_explicit_saves
from memory.models import (
    CaptureRequest,
    ChatMessageContext,
    ControlRequest,
    MemoryContextBundle,
    MemoryTurnRequest,
    PrincipalScope,
    RetrievalRequest,
)
from memory.query_planning import build_memory_query_plan, infer_memory_intent
from memory.retention import bind_retention_context, should_suppress_trace_persistence

from .agent_state import AgentStatus, MainTaskResult, OutcomeEvaluation, TokenUsage, UserMessage
from .conversation import ConversationDecision, ConversationModel, MemoryOnlyConversation, render_memory_bundle
from .pre_context import PreContextBuilder
from .tracer import ensure_session_run_dir, record_event, trace_session


_ACTION_RE = re.compile(
    r"^\s*(?:please\s+)?(?:open|launch|close|send|write|create|edit|delete|download|upload|browse|search\s+(?:the\s+)?web|book|schedule|run|execute|click|navigate|find)\b",
    re.IGNORECASE,
)
_MEMORY_WRITE_RE = re.compile(
    r"\b(?:remember|save|store|keep\s+in\s+memory|note\s+that|correct|update)\b",
    re.IGNORECASE,
)
_MEMORY_ACTION_CONTEXT_RE = re.compile(
    r"\b(?:remember|save|store|memory|saved|usual|favorite|prefer|preference)\b|\band\b",
    re.IGNORECASE,
)
_COMPOSITION_RE = re.compile(
    r"\b(?:write|make|create|compose|draft|generate|summari[sz]e|describe|introduce|profile|biograph|poem|story)\b",
    re.IGNORECASE,
)


def _conversation_config(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(1, value)


@dataclass
class RuntimeUsage:
    model_calls: int = 0
    memory_calls: int = 0
    tokens: int = 0


@dataclass
class RuntimeMetrics:
    direct_handlers: int = 0
    conversation_model_calls: int = 0
    memory_tool_calls: int = 0
    main_agent_entries: int = 0
    responses: int = 0
    clarifications: int = 0
    handoffs: int = 0
    latency_ms: list[float] = field(default_factory=list)

    @property
    def p50_latency_ms(self) -> float:
        return _percentile(self.latency_ms, 0.50)

    @property
    def p95_latency_ms(self) -> float:
        return _percentile(self.latency_ms, 0.95)


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * fraction))))
    return float(ordered[index])


class AtlasRuntime:
    """Single ingress boundary shared by both Atlas frontends."""

    def __init__(
        self,
        main_agent: Any,
        *,
        memory_service: Any = None,
        conversation_model: Any = None,
        agenda_source: Any = None,
    ) -> None:
        self.main_agent = main_agent
        self.memory_service = memory_service or getattr(main_agent, "_memory_service", None)
        self._conversation_model = conversation_model
        self._context_builder = PreContextBuilder(self.memory_service, agenda_source)
        self.last_route = "direct"
        self.last_usage = RuntimeUsage()
        self.metrics = RuntimeMetrics()

    @property
    def principal(self) -> Optional[PrincipalScope]:
        principal = getattr(self.main_agent, "_principal", None)
        if principal is not None:
            return principal
        if self.memory_service is None:
            return None
        return self.memory_service.default_principal()

    def _recent_turns(self) -> list[ChatMessageContext]:
        state = self.main_agent.get_state() if hasattr(self.main_agent, "get_state") else None
        history = list(getattr(state, "chat_history", []) or []) if state is not None else []
        return [ChatMessageContext(role="user", content=str(item.content)[:1200]) for item in history[-4:]]

    def _result(self, text: str, *, route: str = "direct", waiting: bool = False) -> MainTaskResult:
        state = self.main_agent.get_state()
        state.status = AgentStatus.WAITING_FOR_HUMAN if waiting else AgentStatus.COMPLETED
        state.final_answer = text
        self.last_route = route
        return MainTaskResult(
            session_id=state.session_id,
            status=state.status,
            summary=text,
            answer=text,
            objective=state.task.objective,
            outcome=OutcomeEvaluation(objective_achieved=not waiting, evidence=[]),
            errors=list(state.errors),
            trace_path=state.trace_path,
            token_usage=state.token_usage.model_copy() if hasattr(state.token_usage, "model_copy") else TokenUsage(),
            memory_receipts=list(state.memory_receipts),
        )

    def _memory_enabled(self, principal: Optional[PrincipalScope]) -> bool:
        if self.memory_service is None or principal is None:
            return False
        try:
            settings = self.memory_service.get_settings(principal)
            return bool(settings.memory_enabled and settings.retrieval_enabled)
        except Exception:
            return False

    def _direct_memory_answer(self, text: str, principal: Optional[PrincipalScope], *, turn_id: str) -> Optional[str]:
        if not self._memory_enabled(principal) or principal is None:
            return None
        intent = infer_memory_intent(text)
        if (
            not intent.is_memory_question
            or _COMPOSITION_RE.search(text)
            or intent.is_inspect_request
            or intent.mode_hint not in {"exact", "contact"}
            or not intent.target_predicates
        ):
            return None
        plan = build_memory_query_plan(
            MemoryTurnRequest(
                principal=principal,
                task_id=getattr(self.main_agent.get_state(), "session_id", ""),
                turn_id=turn_id,
                raw_user_text=text,
                requested_purpose="conversation",
                retention_mode=getattr(self.main_agent.get_state(), "retention_mode", "normal"),
            )
        )
        bundle = self.memory_service.retrieve(
            RetrievalRequest(
                principal=principal,
                task_id=plan.task_id,
                turn_id=plan.turn_id,
                purpose="conversation",
                explicit_entity_refs=list(plan.target_entities),
                target_predicates=list(plan.target_predicates),
                topic_query=plan.raw_user_query,
                raw_user_query=plan.raw_user_query,
                lexical_query=plan.lexical_query,
                semantic_query=plan.semantic_query,
                semantic_mode=getattr(self.memory_service, "semantic_default_mode", "disabled"),
                required_slots=list(plan.required_slots),
                allowed_context_kinds=list(plan.allowed_context_kinds),
                contact_access_intent=plan.contact_access_intent,
                include_history=plan.history_requested,
                temporal_filter=plan.temporal_filter,
                token_budget=plan.token_budget,
                mode_hint=plan.mode_hint,
                query_plan=plan,
            )
        )
        if bundle.unavailable or bundle.conflicts or bundle.missing_slots:
            return None
        records = [*bundle.preferences, *bundle.facts]
        if len(records) != 1:
            return None
        record = records[0]
        return f"{record.rendered_claim} (memory reference {record.memory_id}@{record.revision})"

    def _apply_control(self, text: str, principal: Optional[PrincipalScope], *, turn_id: str) -> Optional[MainTaskResult]:
        proposal = deterministic_parse_controls_and_explicit_saves(text)
        if proposal is not None and proposal.control_kind == "forget":
            remaining = re.sub(r"\b(?:forget|delete|remove|erase)\b", "", text, flags=re.IGNORECASE)
            if _MEMORY_WRITE_RE.search(remaining):
                return None
        if proposal is None and not _MEMORY_WRITE_RE.search(text):
            return None
        with self._conversation_trace(text) as recorder:
            result = self._apply_control_inner(text, principal, turn_id=turn_id, proposal=proposal)
            if result is not None:
                self._finish_conversation_trace(recorder, result)
            return result

    def _apply_control_inner(
        self,
        text: str,
        principal: Optional[PrincipalScope],
        *,
        turn_id: str,
        proposal: Any = None,
    ) -> Optional[MainTaskResult]:
        if self.memory_service is None or principal is None:
            return None
        proposal = proposal or deterministic_parse_controls_and_explicit_saves(text)
        if proposal is None and not _MEMORY_WRITE_RE.search(text):
            return None
        receipt, service_proposal = self.memory_service.interpret_turn_controls(
            principal,
            conversation_id=self.main_agent.get_state().session_id,
            message_pos=int(turn_id or 1),
            user_message=text,
            recent_turns=self._recent_turns(),
        )
        proposal = service_proposal or proposal
        if receipt is None:
            if proposal is not None and (
                proposal.proposed_assertions or proposal.proposed_notes or proposal.proposed_entities
            ):
                receipt = self.memory_service.capture(
                    CaptureRequest(
                        principal=principal,
                        conversation_id=self.main_agent.get_state().session_id,
                        message_pos=int(turn_id or 1),
                        source_text=text,
                        retention_mode=getattr(self.main_agent.get_state(), "retention_mode", "normal"),
                        recent_turns=self._recent_turns(),
                        precomputed_proposal=proposal,
                    )
                )
                self.main_agent.get_state().memory_receipts.append(receipt.model_dump(mode="json"))
                if not proposal.has_task_component:
                    changed = len(
                        set(receipt.saved_ids) | set(receipt.updated_ids) | set(receipt.corroborated_ids)
                    )
                    self._record_turn(text)
                    if changed:
                        return self._result(f"Saved to memory ({changed} item(s)).", route="direct")
                    if receipt.clarifications:
                        return self._result(" ".join(receipt.clarifications), route="direct", waiting=True)
                    return self._result("No new memory was saved.", route="direct")
        if receipt is None:
            return None
        self.main_agent.get_state().memory_receipts.append(receipt.model_dump(mode="json"))
        if receipt.status == "clarification_required":
            self._record_turn(text)
            return self._result(receipt.reply_text, route="direct", waiting=True)
        if not proposal.has_task_component:
            self._record_turn(text)
            return self._result(receipt.reply_text, route="direct")
        return None

    def _execute_memory_writes(
        self,
        text: str,
        principal: PrincipalScope,
        *,
        turn_id: str,
        operations: list[Any],
    ) -> list[Any]:
        if not any(item.operation in {"add", "update", "delete"} for item in operations):
            return []
        state = self.main_agent.get_state()
        operation_prefix = f"conversation:{state.session_id}:{turn_id}:memory"
        receipt, proposal = self.memory_service.interpret_turn_controls(
            principal,
            conversation_id=state.session_id,
            message_pos=int(turn_id or 1),
            user_message=text,
            recent_turns=self._recent_turns(),
            operation_id=operation_prefix,
        )
        receipts: list[Any] = []
        if receipt is not None:
            receipts.append(receipt)
        if proposal is not None and receipt is not None and proposal.forget_requests:
            for index, selector in enumerate(proposal.forget_requests[1:], start=2):
                receipts.append(
                    self.memory_service.process_controls(
                        ControlRequest(
                            principal=principal,
                            operation_id=f"{operation_prefix}:delete:{index}",
                            conversation_id=state.session_id,
                            message_pos=int(turn_id or 1),
                            control_kind="forget",
                            user_text=text,
                            forget_selector=selector,
                        )
                    )
                )
        has_capture_operation = any(item.operation in {"add", "update"} for item in operations)
        has_capture_proposal = proposal is not None and (
            proposal.proposed_assertions or proposal.proposed_notes or proposal.proposed_entities
        )
        if (has_capture_proposal or (has_capture_operation and proposal is None)) and not (
            receipt is not None and receipt.status == "clarification_required"
        ):
            capture_proposal = proposal.model_copy(update={"forget_requests": []}) if proposal is not None else None
            receipts.append(
                self.memory_service.capture(
                    CaptureRequest(
                        principal=principal,
                        operation_id=f"{operation_prefix}:capture",
                        conversation_id=state.session_id,
                        message_pos=int(turn_id or 1),
                        source_text=text,
                        retention_mode=getattr(state, "retention_mode", "normal"),
                        recent_turns=self._recent_turns(),
                        precomputed_proposal=capture_proposal,
                    )
                )
            )
        for item in receipts:
            state.memory_receipts.append(item.model_dump(mode="json"))
        return receipts

    @staticmethod
    def _memory_write_blocker(receipts: list[Any]) -> Optional[str]:
        for receipt in receipts:
            status = str(getattr(receipt, "status", ""))
            if status == "clarification_required":
                return str(getattr(receipt, "reply_text", "Please clarify the memory request.") or "Please clarify the memory request.")
            if status in {"unavailable", "rejected", "skipped"}:
                return "I could not safely complete the requested memory change."
        return None

    @staticmethod
    def _memory_write_summary(receipts: list[Any]) -> str:
        changed = 0
        for receipt in receipts:
            if hasattr(receipt, "saved_ids"):
                changed += len(getattr(receipt, "saved_ids", []) or [])
                changed += len(getattr(receipt, "updated_ids", []) or [])
                changed += len(getattr(receipt, "deleted_ids", []) or [])
            else:
                changed += int(getattr(receipt, "deleted_count", 0) or 0)
                changed += int(getattr(receipt, "updated_count", 0) or 0)
                changed += len(getattr(receipt, "affected_ids", []) or [])
        return f"Memory updated ({changed} item(s))." if changed else "No memory changes were made."

    @staticmethod
    def _decision_needs_memory(decision: ConversationDecision) -> bool:
        return bool(decision.memory_operations)

    def _conversation(self, text: str, principal: Optional[PrincipalScope], *, turn_id: str) -> MainTaskResult:
        model = self._conversation_model or ConversationModel()
        recent_turns = self._recent_turns()
        personalization_context, agenda_context = self._context_builder.build(
            principal,
            recent_turns,
            self.main_agent.get_state(),
            retention_mode=getattr(self.main_agent.get_state(), "retention_mode", "normal"),
        )
        if principal is None or self.memory_service is None or not self._memory_enabled(principal):
            with self._conversation_trace(text) as recorder:
                decision, tokens = model.decide(
                    text,
                    recent_turns,
                    current_objective=getattr(self.main_agent.get_state().task, "objective", ""),
                    retention_mode=getattr(self.main_agent.get_state(), "retention_mode", "normal"),
                    personalization_context=personalization_context,
                    agenda_context=agenda_context,
                )
                self.last_usage = RuntimeUsage(model_calls=1, tokens=tokens)
                if self._decision_needs_memory(decision):
                    self._record_turn(text)
                    result = self._result(
                        "Memory is not available in this session, so I cannot complete that memory request.",
                        route="conversation",
                        waiting=True,
                    )
                    self._finish_conversation_trace(recorder, result)
                    return result
                if decision.decision == "respond":
                    self._record_turn(text)
                    result = self._result(decision.response_text or "", route="conversation")
                    self._finish_conversation_trace(recorder, result)
                    return result
                if decision.decision == "clarify":
                    self._record_turn(text)
                    result = self._result(
                        decision.clarification_question or "Could you clarify that?",
                        route="conversation",
                        waiting=True,
                    )
                    self._finish_conversation_trace(recorder, result)
                    return result
                record_event("ROUTE", "main_handoff", reason=decision.handoff_reason or "conversation_model")
            return self._run_main(text)
        lane = MemoryOnlyConversation(
            self.memory_service,
            principal,
            model,
            max_memory_calls=_conversation_config("ATLAS_CONVERSATION_MAX_MEMORY_CALLS", 2),
        )
        with self._conversation_trace(text) as recorder:
            decision, bundle, tokens = lane.decide(
                text,
                recent_turns,
                conversation_id=self.main_agent.get_state().session_id,
                turn_id=turn_id,
                current_objective=getattr(self.main_agent.get_state().task, "objective", ""),
                retention_mode=getattr(self.main_agent.get_state(), "retention_mode", "normal"),
                personalization_context=personalization_context,
                agenda_context=agenda_context,
            )
            self.last_usage = RuntimeUsage(model_calls=lane.model_calls, memory_calls=lane.memory_calls, tokens=tokens)
            if bundle is not None:
                state = self.main_agent.get_state()
                state.ephemeral_memory_bundle = bundle
                state.memory_bundle_id = bundle.bundle_id
                state.memory_generation = bundle.generation
                state.memory_deletion_generation = bundle.deletion_generation
            if decision.decision == "clarify":
                self._record_turn(text)
                result = self._result(decision.clarification_question or "Could you clarify that?", route="conversation", waiting=True)
                self._finish_conversation_trace(recorder, result)
                return result

            write_receipts = self._execute_memory_writes(
                text,
                principal,
                turn_id=turn_id,
                operations=decision.memory_operations,
            )
            self.last_usage.memory_calls += 1 if write_receipts else 0
            write_blocker = self._memory_write_blocker(write_receipts)
            if write_blocker:
                self._record_turn(text)
                result = self._result(write_blocker, route="conversation", waiting=True)
                self._finish_conversation_trace(recorder, result)
                return result

            if decision.decision == "respond":
                self._record_turn(text)
                response_text = decision.response_text or (self._memory_write_summary(write_receipts) if write_receipts else "")
                result = self._result(response_text, route="conversation")
                self._finish_conversation_trace(recorder, result)
                return result
            if bundle is not None and not self._within_handoff_budget(bundle):
                self._record_turn(text)
                result = self._result(
                    "That request needs more memory context than this turn can safely hand off. Could you narrow it down?",
                    route="conversation",
                    waiting=True,
                )
                self._finish_conversation_trace(recorder, result)
                return result
            if decision.task is not None:
                read_ids = {
                    item.operation_id
                    for item in decision.memory_operations
                    if item.operation == "read"
                }
                required_reads = read_ids.intersection(decision.task.depends_on)
                if required_reads and (
                    bundle is None
                    or bundle.unavailable
                    or bool(bundle.conflicts)
                    or bool(bundle.missing_slots)
                ):
                    self._record_turn(text)
                    result = self._result(
                        "I need clarification before I can continue because the required saved information is unavailable or ambiguous.",
                        route="conversation",
                        waiting=True,
                    )
                    self._finish_conversation_trace(recorder, result)
                    return result
            record_event("ROUTE", "main_handoff", reason=decision.handoff_reason or "conversation_model")
        return self._run_main(text, bundle=bundle)

    @contextmanager
    def _conversation_trace(self, text: str):
        state = self.main_agent.get_state()
        retention_context = None
        resolver = getattr(self.main_agent, "_resolve_retention_for_turn", None)
        if callable(resolver):
            try:
                retention_context = resolver(text)
            except Exception:
                retention_context = None
        retention_scope = bind_retention_context(retention_context) if retention_context is not None else nullcontext()
        with retention_scope:
            run_dir = None
            if not should_suppress_trace_persistence(retention_context):
                run_dir = ensure_session_run_dir(state.session_id)
            with trace_session(state.session_id, run_dir=run_dir) as recorder:
                state.trace_path = str(recorder.path) if recorder.path is not None else None
                record_event("SESSION", "conversation_turn_started")
                yield recorder

    @staticmethod
    def _finish_conversation_trace(recorder: Any, result: MainTaskResult) -> None:
        record_event("RESULT", "turn_completed", status=getattr(result.status, "value", result.status))
        recorder.write_result(result)

    def _run_main(self, text: str, *, bundle: Optional[MemoryContextBundle] = None) -> MainTaskResult:
        state = self.main_agent.get_state()
        if bundle is not None:
            state.ephemeral_memory_bundle = bundle
            state.memory_bundle_id = bundle.bundle_id
            state.memory_generation = bundle.generation
            state.memory_deletion_generation = bundle.deletion_generation
        self.last_route = "main"
        return self.main_agent.run(text)

    @staticmethod
    def _within_handoff_budget(bundle: MemoryContextBundle) -> bool:
        try:
            max_bytes = max(1024, int(os.environ.get("ATLAS_HANDOFF_MAX_BYTES", "12000")))
        except (TypeError, ValueError):
            max_bytes = 12000
        payload = json.dumps(render_memory_bundle(bundle), ensure_ascii=False).encode("utf-8")
        return len(payload) <= max_bytes

    def handle_turn(self, user_text: str) -> MainTaskResult:
        started = time.perf_counter()
        self.last_usage = RuntimeUsage()
        text = (user_text or "").strip()
        if not text:
            self._record_metrics(started, "direct", direct=True, clarification=True)
            return self._result("Please enter a request.", route="direct", waiting=True)
        state = self.main_agent.get_state()
        turn_id = self._next_turn_id(state)
        principal = self.principal
        control_result = self._apply_control(text, principal, turn_id=turn_id)
        if control_result is not None:
            self._record_metrics(started, self.last_route, direct=True, clarification=control_result.status == AgentStatus.WAITING_FOR_HUMAN)
            return control_result
        state_status = getattr(state.status, "value", state.status)
        if state.plan and state_status not in {"COMPLETED", "FAILED", "CANCELLED", "IDLE"}:
            result = self._run_main(text)
            self._record_metrics(started, "main", handoff=True)
            return result
        try:
            direct_memory = self._direct_memory_answer(text, principal, turn_id=turn_id)
        except Exception:
            direct_memory = None
        if direct_memory is not None:
            self.last_usage.memory_calls = 1
            self._record_turn(text)
            result = self._result(direct_memory, route="direct")
            self._record_metrics(started, "direct", direct=True)
            return result
        if _ACTION_RE.search(text) and not _MEMORY_ACTION_CONTEXT_RE.search(text):
            result = self._run_main(text)
            self._record_metrics(started, "main", handoff=True)
            return result
        try:
            result = self._conversation(text, principal, turn_id=turn_id)
            route = self.last_route
            self._record_metrics(
                started,
                route,
                clarification=result.status == AgentStatus.WAITING_FOR_HUMAN,
                handoff=route == "main",
            )
            return result
        except Exception as exc:
            if _ACTION_RE.search(text) and not _MEMORY_ACTION_CONTEXT_RE.search(text):
                result = self._run_main(text)
                self._record_metrics(started, "main", handoff=True)
                return result
            self._record_turn(text)
            self._record_metrics(started, "conversation", clarification=True)
            return self._result(f"I couldn't process that request: {exc}", route="conversation", waiting=True)

    @staticmethod
    def _next_turn_id(state: Any) -> str:
        return str(max(len(getattr(state, "chat_history", []) or []), int(getattr(state, "next_message_pos", 0)) + 1))

    def _record_turn(self, text: str) -> None:
        state = self.main_agent.get_state()
        state.chat_history.append(UserMessage(content=text))
        state.allocate_message_pos()

    def _record_metrics(
        self,
        started: float,
        route: str,
        *,
        direct: bool = False,
        clarification: bool = False,
        handoff: bool = False,
    ) -> None:
        self.last_route = route
        self.metrics.latency_ms.append((time.perf_counter() - started) * 1000.0)
        self.metrics.conversation_model_calls += self.last_usage.model_calls
        self.metrics.memory_tool_calls += self.last_usage.memory_calls
        if direct:
            self.metrics.direct_handlers += 1
        if route == "main":
            self.metrics.main_agent_entries += 1
        if route == "conversation" and not clarification:
            self.metrics.responses += 1
        if clarification:
            self.metrics.clarifications += 1
        if handoff or route == "main":
            self.metrics.handoffs += 1
