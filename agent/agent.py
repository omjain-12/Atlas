from datetime import datetime, timezone
import os
from pathlib import Path
import threading
from typing import Any, List, Optional, Union

from capabilities.cancellation import RunCancelledError, bind_cancel_event
from capabilities.runtime_flags import flag_enabled
from memory.retention import bind_retention_context, build_retention_context, should_suppress_trace_persistence

from .agent_state import (
    AgentState,
    AgentStatus,
    AgentType,
    Artifact,
    HumanDecision,
    HumanDecisionAction,
    HumanInterventionKind,
    HumanInterventionRequest,
    MainTaskResult,
    MessageIntent,
    OutcomeEvaluation,
    TaskStepStatus,
    UserMessage,
)
from .execution import HumanHandler, MainExecutionController
from .planner import MainPlanner
from .rulebook import RulebookError, get_rulebook
from .task_interpreter import TaskInterpreter
from .tracer import ensure_session_run_dir, record_event, trace_session
from .worker_adapter import WorkerAdapter


class MainAgent:
    """Central orchestrator managing user interaction, BrowserAgent, and DesktopAgent."""

    def __init__(
        self,
        browser_agent=None,
        desktop_agent=None,
        human_handler: Optional[HumanHandler] = None,
        *,
        memory_service: Any = None,
        principal: Any = None,
        diagnostic_mode: str = "minimized",
        front_door: Any = None,
    ):
        self._browser_agent = browser_agent
        self._desktop_agent = desktop_agent
        self._human_handler = human_handler
        self._memory_service = memory_service
        if principal is None and memory_service is not None:
            from memory.models import PrincipalScope

            principal = PrincipalScope(
                owner_id=memory_service.default_owner_id,
                workspace_id=memory_service.default_workspace_id,
            )
        self._principal = principal
        self._diagnostic_mode = diagnostic_mode
        self._front_door = front_door
        self._front_door_explicitly_provided = front_door is not None
        self._state = AgentState(
            memory_service=memory_service,
            memory_principal=principal,
        )
        self._cancel_event = threading.Event()

    def _get_front_door(self) -> Optional[Any]:
        if self._memory_service is None or self._principal is None:
            return None
        from memory.front_door import FrontDoor, front_door_enabled, front_door_shadow_enabled

        if self._front_door_explicitly_provided:
            return self._front_door
        if not (front_door_enabled() or front_door_shadow_enabled()):
            return None
        if self._front_door is None:
            has_model = bool(
                os.environ.get("API_KEY")
                and (
                    os.environ.get("ATLAS_FRONT_DOOR_MODEL")
                    or os.environ.get("EXECUTION_MODELS_FAST")
                    or os.environ.get("MAIN_EXECUTION_MODELS")
                )
            )
            gw_llm = None
            if has_model:
                from memory.front_door_llm import AtlasFrontDoorLLM

                gw_llm = AtlasFrontDoorLLM()
            self._front_door = FrontDoor(self._memory_service, front_door_llm=gw_llm)
        return self._front_door

    def _evaluate_front_door_turn(
        self,
        *,
        user_message: str,
        recent_turns: List[Any],
        turn_msg_pos: int,
        control_proposal: Any,
        ctrl_receipt: Any,
        is_waiting_for_human: bool,
    ) -> Optional[Any]:
        if self._state.front_door_attempted:
            return None
        gw = self._get_front_door()
        if gw is None or self._principal is None:
            return None
        from memory.models import FrontDoorRequest

        eff_principal = self._principal
        if self._state.temporary_session and not getattr(self._principal, "temporary_session", False):
            eff_principal = self._principal.model_copy(update={"temporary_session": True})

        gw_req = FrontDoorRequest(
            principal=eff_principal,
            conversation_id=self._state.session_id,
            task_id=self._state.session_id,
            turn_id=str(len(self._state.chat_history)),
            message_pos=turn_msg_pos,
            user_text=user_message,
            recent_turns=recent_turns,
            current_objective=self._state.task.objective or "",
            control_proposal=control_proposal,
            control_receipt=ctrl_receipt,
            retention_mode=(
                "temporary"
                if self._state.temporary_session
                else getattr(self._state, "retention_mode", "normal")
            ),
            diagnostic_mode=self._diagnostic_mode,  # type: ignore[arg-type]
            is_waiting_for_human=is_waiting_for_human,
        )
        gw_res = gw.evaluate_turn(gw_req, state=self._state)
        self._state.front_door_attempted = True
        self._state.front_door_decision = gw_res.decision
        self._state.front_door_handoff = gw_res.handoff
        if gw_res.query_plan is not None:
            self._state.active_memory_query_plan = gw_res.query_plan
        if gw_res.bundle is not None:
            self._state.ephemeral_memory_bundle = gw_res.bundle
            self._state.memory_bundle_id = gw_res.bundle.bundle_id
            self._state.memory_generation = gw_res.bundle.generation
            self._state.memory_deletion_generation = gw_res.bundle.deletion_generation

        record_event(
            "FRONT_DOOR",
            "front_door_evaluated",
            disposition=gw_res.decision.disposition.value,
            shadow_disposition=(
                gw_res.shadow_decision.disposition.value
                if gw_res.shadow_decision is not None
                else None
            ),
            policy_reason_codes=list(gw_res.decision.policy_reason_codes),
            required_capabilities=list(gw_res.decision.required_capabilities),
            bundle_id=gw_res.decision.bundle_id,
            bundle_generation=gw_res.decision.bundle_generation,
            model_used=gw_res.decision.model_used,
            model_name=gw_res.decision.model_name,
            fact_count=(
                len(gw_res.bundle.facts) + len(gw_res.bundle.preferences)
                if gw_res.bundle is not None
                else 0
            ),
            conflict_count=len(gw_res.bundle.conflicts) if gw_res.bundle is not None else 0,
            missing_slot_count=len(gw_res.decision.missing_slots),
            latency_ms=round(gw_res.latency_ms, 2),
            tokens_used=gw_res.tokens_used,
        )
        return gw_res

    def _apply_front_door_terminal_or_clarify(
        self,
        gw_res: Any,
        *,
        user_message: str,
        recorder: Any,
    ) -> Optional[MainTaskResult]:
        from memory.models import FrontDoorDisposition

        disp = gw_res.decision.disposition
        if disp == FrontDoorDisposition.RESPOND:
            if not self._state.task.objective:
                self._state.task.objective = user_message
            self._state.pending_human_request = None
            self._state.human_intervention_reason = None
            self._state.status = AgentStatus.COMPLETED
            self._state.final_answer = gw_res.decision.response_text or ""
            result = self._build_result()
            record_event("RESULT", "task_finished", status=result.status, summary=result.summary, result=result)
            recorder.write_result(result)
            return result

        if disp == FrontDoorDisposition.CLARIFY:
            prompt = gw_res.decision.clarification_question or "Please clarify your memory request."
            if not self._state.task.objective:
                self._state.task.objective = user_message
            self._state.pending_human_request = HumanInterventionRequest(
                step_id="front_door",
                source_agent=AgentType.FRONT_DOOR,
                kind=HumanInterventionKind.INPUT_REQUIRED,
                reason="Memory front_door clarification required.",
                prompt=prompt,
                options=["Cancel"],
            )
            self._state.human_intervention_reason = prompt
            self._state.status = AgentStatus.WAITING_FOR_HUMAN
            self._state.final_answer = prompt
            result = self._build_result()
            recorder.write_result(result)
            return result

        return None

    @staticmethod
    def _restore_front_door_context(state: AgentState, gw_res: Optional[Any]) -> None:
        if gw_res is None:
            return
        state.front_door_attempted = True
        state.front_door_decision = gw_res.decision
        state.front_door_handoff = gw_res.handoff
        if gw_res.query_plan is not None:
            state.active_memory_query_plan = gw_res.query_plan
        if gw_res.bundle is not None:
            state.ephemeral_memory_bundle = gw_res.bundle
            state.memory_bundle_id = gw_res.bundle.bundle_id
            state.memory_generation = gw_res.bundle.generation
            state.memory_deletion_generation = gw_res.bundle.deletion_generation

    def set_memory_principal(self, principal: Any) -> None:
        self._principal = principal
        self._state.memory_principal = principal
        if principal is not None and getattr(principal, "temporary_session", False):
            self._state.temporary_session = True
            self._state.retention_mode = "temporary"

    def set_memory_context(self, memory_service: Any, principal: Any = None) -> None:
        """Bind or refresh both MemoryService and PrincipalScope for this agent."""
        self._memory_service = memory_service
        self._state.memory_service = memory_service
        if principal is None and memory_service is not None:
            principal = memory_service.default_principal()
        if principal is not None:
            self.set_memory_principal(principal)
        else:
            self._principal = None
            self._state.memory_principal = None

    def cancel(self) -> None:
        """Signal cooperative cancellation to the active run and its workers."""
        self._cancel_event.set()

    def reset_cancel(self) -> None:
        """Clear cancellation state before starting a fresh run."""
        self._cancel_event.clear()

    def run(self, user_message: str) -> MainTaskResult:
        with bind_cancel_event(self._cancel_event):
            return self._run_with_cancel(user_message)

    def _resolve_retention_for_turn(self, user_message: str = "") -> Any:
        if self._memory_service is None or self._principal is None:
            if self._state.temporary_session:
                return build_retention_context(
                    retention_mode="temporary",
                    diagnostic_mode="off",
                    conversation_id=self._state.session_id,
                    temporary_session=True,
                )
            return None
        from memory.models import PrincipalScope

        eff_principal = self._principal
        if self._state.temporary_session and not getattr(self._principal, "temporary_session", False):
            eff_principal = self._principal.model_copy(update={"temporary_session": True})
        ctx = self._memory_service.resolve_ingress_retention(
            eff_principal,
            conversation_id=self._state.session_id,
            user_message=user_message,
            diagnostic_mode=self._diagnostic_mode,
        )
        if ctx.temporary_session:
            self._state.temporary_session = True
            self._state.retention_mode = "temporary"
        elif ctx.retention_mode == "no_save":
            self._state.retention_mode = "no_save"
        else:
            self._state.retention_mode = ctx.retention_mode
        self._state.retention_context = ctx
        return ctx

    def _run_with_cancel(self, user_message: str) -> MainTaskResult:
        retention_ctx = self._resolve_retention_for_turn(user_message)
        with bind_retention_context(retention_ctx):
            message = UserMessage(content=user_message)
            self._state.chat_history.append(message)
            turn_msg_pos = self._state.allocate_message_pos()

            suppress_disk = should_suppress_trace_persistence(retention_ctx)
            run_dir = None if suppress_disk else ensure_session_run_dir(self._state.session_id)
            self._state.run_dir = str(run_dir) if run_dir is not None else ""

            with trace_session(self._state.session_id, run_dir=run_dir) as recorder:
                if recorder.path is not None and not suppress_disk:
                    self._state.trace_path = str(recorder.path)
                else:
                    self._state.trace_path = None
                record_event("SESSION", "message_received", content=user_message)

                turn_receipts: list[dict] = []
                control_proposal = None
                ctrl_receipt = None
                recent_turns: list[Any] = []
                self._state.front_door_attempted = False
                self._state.front_door_decision = None
                self._state.front_door_handoff = None
                if self._memory_service is not None and self._principal is not None:
                    from memory.models import CaptureRequest, ChatMessageContext

                    recent_turns = [
                        ChatMessageContext(role="user", content=m.content)
                        for m in self._state.chat_history[-6:-1]
                    ]
                    ctrl_receipt, control_proposal = self._memory_service.interpret_turn_controls(
                        self._principal,
                        conversation_id=self._state.session_id,
                        message_pos=turn_msg_pos,
                        user_message=user_message,
                        recent_turns=recent_turns,
                    )
                    if ctrl_receipt is not None:
                        receipt_dump = ctrl_receipt.model_dump(mode="json")
                        turn_receipts.append(receipt_dump)
                        self._state.memory_receipts.append(receipt_dump)
                        if ctrl_receipt.invalidate_dependent_steps or ctrl_receipt.control_kind in {
                            "forget",
                            "edit",
                            "no_save",
                            "temporary_session",
                        }:
                            self._memory_service.revoke_grants(
                                owner_id=self._principal.owner_id,
                                workspace_id=self._principal.workspace_id,
                                task_id=self._state.session_id,
                            )
                            self._state.ephemeral_step_contexts.clear()
                            self._state.ephemeral_memory_bundle = None
                            self._state.active_memory_query_plan = None
                            self._state.compressed_summary_tainted = True
                            self._state.plan_generation += 1
                        if ctrl_receipt.temporary_session:
                            self._state.temporary_session = True
                            self._state.retention_mode = "temporary"
                            retention_ctx = self._resolve_retention_for_turn(user_message)
                        elif ctrl_receipt.no_save_active and self._state.retention_mode == "normal":
                            self._state.retention_mode = "no_save"

                        if ctrl_receipt.status == "clarification_required":
                            pending_ctx: dict[str, Any] = {"control_kind": ctrl_receipt.control_kind}
                            if ctrl_receipt.control_kind == "forget" and control_proposal and control_proposal.forget_requests:
                                pending_ctx["forget_selector"] = control_proposal.forget_requests[0].model_dump(mode="json")
                            self._state.pending_human_request = HumanInterventionRequest(
                                step_id="memory_control",
                                kind=HumanInterventionKind.INPUT_REQUIRED,
                                reason="Memory control clarification required.",
                                prompt=ctrl_receipt.reply_text,
                                context=pending_ctx,
                                options=["Confirm", "Cancel"],
                            )
                            self._state.human_intervention_reason = ctrl_receipt.reply_text
                            self._state.status = AgentStatus.WAITING_FOR_HUMAN
                            self._state.final_answer = ctrl_receipt.reply_text
                            result = self._build_result()
                            recorder.write_result(result)
                            return result

                        is_pure_control = (
                            control_proposal is None or not control_proposal.has_task_component
                        )
                        pre_plan_wait = (
                            self._state.status == AgentStatus.WAITING_FOR_HUMAN
                            and (
                                self._state.pending_human_request is None
                                or self._state.pending_human_request.step_id is None
                            )
                            and not self._state.plan
                        )
                        if is_pure_control:
                            if self._state.status != AgentStatus.WAITING_FOR_HUMAN or pre_plan_wait:
                                self._state.pending_human_request = None
                                self._state.human_intervention_reason = None
                                self._state.status = AgentStatus.COMPLETED
                                self._state.final_answer = ctrl_receipt.reply_text
                                result = self._build_result()
                                recorder.write_result(result)
                                return result
                            # If a control-only message arrived while paused on a step, update answer cleanly.
                            self._state.final_answer = ctrl_receipt.reply_text
                            return self._build_result()

                    # Capture only explicit memory intent; read-only turns stay model-free here.
                    settings = self._memory_service.get_settings(self._principal)
                    capture_requested = bool(
                        WorkerAdapter.has_explicit_memory_save_intent(user_message)
                        or control_proposal is not None
                        or (
                            control_proposal is not None
                            and (
                                control_proposal.proposed_assertions
                                or control_proposal.proposed_notes
                                or control_proposal.proposed_entities
                            )
                        )
                    )
                    if (
                        settings.memory_enabled
                        and not self._state.temporary_session
                        and self._state.retention_mode not in {"no_save", "temporary"}
                        and settings.capture_enabled
                        and capture_requested
                    ):
                        cap_receipt = self._memory_service.capture(
                            CaptureRequest(
                                principal=self._principal,
                                conversation_id=self._state.session_id,
                                message_pos=turn_msg_pos,
                                source_text=user_message,
                                retention_mode=self._state.retention_mode,  # type: ignore[arg-type]
                                recent_turns=recent_turns,
                                precomputed_proposal=control_proposal,
                            )
                        )
                        cap_dump = cap_receipt.model_dump(mode="json")
                        turn_receipts.append(cap_dump)
                        self._state.memory_receipts.append(cap_dump)

                        has_memory_payload = bool(
                            control_proposal is not None
                            and (
                                control_proposal.proposed_assertions
                                or control_proposal.proposed_notes
                                or control_proposal.proposed_entities
                            )
                        )
                        if control_proposal is not None and WorkerAdapter.has_memory_task_execution_cue(
                            user_message
                        ):
                            control_proposal.has_task_component = True
                        pre_plan_wait = (
                            self._state.status == AgentStatus.WAITING_FOR_HUMAN
                            and (
                                self._state.pending_human_request is None
                                or self._state.pending_human_request.step_id is None
                            )
                            and not self._state.plan
                        )
                        if (
                            control_proposal is not None
                            and not control_proposal.has_task_component
                            and (has_memory_payload or WorkerAdapter.has_explicit_memory_save_intent(user_message))
                            and (self._state.status != AgentStatus.WAITING_FOR_HUMAN or pre_plan_wait)
                        ):
                            reply = WorkerAdapter.format_memory_capture_reply(
                                self._memory_service, self._principal, cap_receipt
                            )
                            if not self._state.task.objective:
                                self._state.task.objective = user_message
                            self._state.pending_human_request = None
                            self._state.human_intervention_reason = None
                            self._state.status = AgentStatus.COMPLETED
                            self._state.final_answer = reply
                            result = self._build_result()
                            record_event("RESULT", "task_finished", status=result.status, summary=result.summary, result=result)
                            recorder.write_result(result)
                            return result

                pending_req = self._state.pending_human_request
                active_worker_wait = (
                    self._state.status == AgentStatus.WAITING_FOR_HUMAN
                    and pending_req is not None
                    and getattr(pending_req, "source_agent", AgentType.MAIN)
                    != AgentType.FRONT_DOOR
                )
                front_door_clarification_wait = (
                    self._state.status == AgentStatus.WAITING_FOR_HUMAN
                    and pending_req is not None
                    and getattr(pending_req, "source_agent", AgentType.MAIN)
                    == AgentType.FRONT_DOOR
                )
                turn_front_door_res: Optional[Any] = None

                if active_worker_wait:
                    if (
                        self._state.pending_human_request.step_id == "memory_control"
                        and self._memory_service is not None
                        and self._principal is not None
                    ):
                        low_reply = user_message.strip().lower()
                        pending_ctx = self._state.pending_human_request.context or {}
                        if any(tok in low_reply for tok in ("yes", "confirm", "approve", "do it", "go ahead", "proceed")):
                            from memory.models import ControlRequest, ProposedForget

                            raw_fs = pending_ctx.get("forget_selector")
                            fs = ProposedForget.model_validate(raw_fs) if isinstance(raw_fs, dict) else ProposedForget(scope_kind="full_scope")
                            fs.explicit_broad_confirm = True
                            confirmed_rcpt = self._memory_service.process_controls(
                                ControlRequest(
                                    principal=self._principal,
                                    conversation_id=self._state.session_id,
                                    message_pos=len(self._state.chat_history),
                                    control_kind="forget",
                                    user_text=user_message,
                                    forget_selector=fs,
                                )
                            )
                            self._state.memory_receipts.append(confirmed_rcpt.model_dump(mode="json"))
                            self._state.pending_human_request = None
                            self._state.human_intervention_reason = None
                            self._state.ephemeral_memory_bundle = None
                            self._state.active_memory_query_plan = None
                            self._state.ephemeral_step_contexts.clear()
                            self._state.compressed_summary_tainted = True
                            self._state.status = AgentStatus.COMPLETED
                            self._state.final_answer = confirmed_rcpt.reply_text
                            result = self._build_result()
                            recorder.write_result(result)
                            return result
                        if any(tok in low_reply for tok in ("no", "cancel", "deny", "stop", "abort")):
                            self._state.pending_human_request = None
                            self._state.human_intervention_reason = None
                            self._state.status = AgentStatus.CANCELLED
                            self._state.final_answer = "Cancelled memory deletion."
                            result = self._build_result()
                            recorder.write_result(result)
                            return result

                    intent, decision = TaskInterpreter.interpret_human_reply(
                        self._state, self._state.pending_human_request, user_message
                    )
                    message.intent = intent
                    record_event("SESSION", "intent_classified", intent=intent)

                    if intent == MessageIntent.PROGRESS_QUERY:
                        return self._build_progress_result()
                    if intent == MessageIntent.NEW_TASK:
                        self._start_new_task(user_message)
                        for r in turn_receipts:
                            if r not in self._state.memory_receipts:
                                self._state.memory_receipts.append(r)
                        turn_front_door_res = self._evaluate_front_door_turn(
                            user_message=user_message,
                            recent_turns=recent_turns,
                            turn_msg_pos=turn_msg_pos,
                            control_proposal=control_proposal,
                            ctrl_receipt=ctrl_receipt,
                            is_waiting_for_human=False,
                        )
                        if turn_front_door_res is not None:
                            early_result = self._apply_front_door_terminal_or_clarify(
                                turn_front_door_res, user_message=user_message, recorder=recorder
                            )
                            if early_result is not None:
                                return early_result
                        WorkerAdapter.refresh_memory_bundle(
                            self._state,
                            user_message,
                            control_proposal=control_proposal,
                        )
                    elif decision is not None:
                        WorkerAdapter.refresh_memory_bundle(
                            self._state,
                            user_message,
                            control_proposal=control_proposal,
                        )
                        MainExecutionController.apply_human_decision(self._state, decision)
                else:
                    if front_door_clarification_wait and user_message.strip().lower() in {
                        "cancel",
                        "stop",
                        "abort",
                    }:
                        self._state.pending_human_request = None
                        self._state.human_intervention_reason = None
                        self._state.status = AgentStatus.CANCELLED
                        self._state.final_answer = "Cancelled."
                        result = self._build_result()
                        recorder.write_result(result)
                        return result

                    eff_user_msg = user_message
                    if user_message.strip().lower() not in {"cancel", "stop", "abort"}:
                        turn_front_door_res = self._evaluate_front_door_turn(
                            user_message=user_message,
                            recent_turns=recent_turns,
                            turn_msg_pos=turn_msg_pos,
                            control_proposal=control_proposal,
                            ctrl_receipt=ctrl_receipt,
                            is_waiting_for_human=front_door_clarification_wait,
                        )
                        if turn_front_door_res is not None:
                            early_result = self._apply_front_door_terminal_or_clarify(
                                turn_front_door_res, user_message=user_message, recorder=recorder
                            )
                            if early_result is not None:
                                return early_result
                            if turn_front_door_res.handoff is not None:
                                eff_user_msg = turn_front_door_res.handoff.original_objective or user_message
                                if front_door_clarification_wait:
                                    self._state.pending_human_request = None
                                    self._state.human_intervention_reason = None

                    intent = TaskInterpreter.interpret(self._state, eff_user_msg)
                    message.intent = intent
                    record_event("SESSION", "intent_classified", intent=intent)

                    if intent == MessageIntent.PROGRESS_QUERY:
                        return self._build_progress_result()
                    if intent == MessageIntent.CANCEL:
                        self._state.status = AgentStatus.CANCELLED
                        result = self._build_result()
                        recorder.write_result(result)
                        return result
                    if intent == MessageIntent.NEW_TASK:
                        self._start_new_task(eff_user_msg)
                        for r in turn_receipts:
                            if r not in self._state.memory_receipts:
                                self._state.memory_receipts.append(r)
                        self._restore_front_door_context(self._state, turn_front_door_res)
                        WorkerAdapter.refresh_memory_bundle(
                            self._state,
                            eff_user_msg,
                            control_proposal=control_proposal,
                        )
                    elif intent == MessageIntent.MODIFICATION:
                        self._restore_front_door_context(self._state, turn_front_door_res)
                        WorkerAdapter.refresh_memory_bundle(
                            self._state,
                            eff_user_msg,
                            control_proposal=control_proposal,
                        )
                        self._reset_turn_budget()
                        if self._state.plan:
                            new_plan = MainPlanner.replan(self._state, f"User modified task: {eff_user_msg}")
                            self._state.plan = new_plan if new_plan is not None else []
                        self._state.status = (
                            AgentStatus.WAITING_FOR_HUMAN
                            if self._state.pending_human_request is not None
                            else AgentStatus.PLANNING
                        )
                    elif intent == MessageIntent.CONTINUATION:
                        self._restore_front_door_context(self._state, turn_front_door_res)
                        WorkerAdapter.refresh_memory_bundle(
                            self._state,
                            eff_user_msg,
                            control_proposal=control_proposal,
                        )
                        if self._state.status in {
                            AgentStatus.COMPLETED,
                            AgentStatus.FAILED,
                            AgentStatus.CANCELLED,
                            AgentStatus.WAITING_FOR_HUMAN,
                        }:
                            self._activate_continuation(eff_user_msg)

                if self._state.status not in {
                    AgentStatus.CANCELLED,
                    AgentStatus.COMPLETED,
                    AgentStatus.FAILED,
                }:
                    if self._state.ephemeral_memory_bundle is None:
                        WorkerAdapter.refresh_memory_bundle(self._state, self._state.task.objective)
                    record_event(
                        "SESSION",
                        "task_started",
                        objective=self._state.task.objective,
                        requirements=self._state.task.requirements,
                        constraints=self._state.task.constraints,
                        status=self._state.status,
                    )
                    try:
                        MainExecutionController.run(
                            self._state,
                            browser_agent=self._browser_agent,
                            desktop_agent=self._desktop_agent,
                            human_handler=self._human_handler,
                        )
                    except RunCancelledError:
                        self._state.status = AgentStatus.CANCELLED
                        for step in self._state.plan:
                            if step.status in {TaskStepStatus.PENDING, TaskStepStatus.RUNNING}:
                                step.status = TaskStepStatus.CANCELLED
                                step.result_summary = step.result_summary or "Cancelled by user."

                result = self._build_result()
                record_event("RESULT", "task_finished", status=result.status, summary=result.summary, result=result)
                recorder.write_result(result)
                return result

    def respond_to_human(self, decision: Union[HumanDecision, str, bool]) -> MainTaskResult:
        with bind_cancel_event(self._cancel_event):
            return self._respond_to_human_with_cancel(decision)

    def _respond_to_human_with_cancel(self, decision: Union[HumanDecision, str, bool]) -> MainTaskResult:
        if isinstance(decision, str):
            return self.run(decision)
        if isinstance(decision, bool):
            decision = HumanDecision(
                approved=decision,
                action=HumanDecisionAction.APPROVE if decision else HumanDecisionAction.DENY,
                message="Approved" if decision else "Denied",
            )
        if self._state.status != AgentStatus.WAITING_FOR_HUMAN:
            return self._build_result()

        self._state.chat_history.append(
            UserMessage(content=decision.message or decision.action.value, intent=MessageIntent.HUMAN_RESPONSE)
        )
        retention_ctx = self._resolve_retention_for_turn("")
        with bind_retention_context(retention_ctx):
            suppress_disk = should_suppress_trace_persistence(retention_ctx)
            run_dir = None if suppress_disk else ensure_session_run_dir(self._state.session_id)
            self._state.run_dir = str(run_dir) if run_dir is not None else ""

            with trace_session(self._state.session_id, run_dir=run_dir) as recorder:
                if recorder.path is not None and not suppress_disk:
                    self._state.trace_path = str(recorder.path)
                WorkerAdapter.refresh_memory_bundle(self._state)
                MainExecutionController.apply_human_decision(self._state, decision)
                if self._state.status not in {AgentStatus.CANCELLED, AgentStatus.COMPLETED, AgentStatus.FAILED}:
                    try:
                        MainExecutionController.run(
                            self._state,
                            browser_agent=self._browser_agent,
                            desktop_agent=self._desktop_agent,
                            human_handler=self._human_handler,
                        )
                    except RunCancelledError:
                        self._state.status = AgentStatus.CANCELLED
                        for step in self._state.plan:
                            if step.status in {TaskStepStatus.PENDING, TaskStepStatus.RUNNING}:
                                step.status = TaskStepStatus.CANCELLED
                                step.result_summary = step.result_summary or "Cancelled by user."
                result = self._build_result()
                record_event("RESULT", "task_finished", status=result.status, summary=result.summary, result=result)
                recorder.write_result(result)
                return result

    def get_state(self) -> AgentState:
        return self._state

    def _reset_turn_budget(self) -> None:
        """Reset wall-clock budget, replan counter, and prior errors for a new follow-up turn."""
        self._state.start_time = datetime.now(timezone.utc)
        self._state.human_wait_started_at = None
        self._state.human_wait_seconds = 0.0
        self._state.replan_count = 0
        self._state.errors = []

    def _activate_continuation(self, user_message: str) -> None:
        text = user_message.strip()
        if text and text not in self._state.task.requirements:
            self._state.task.requirements.append(f"Follow-up: {text}")
        self._reset_turn_budget()
        self._state.plan = MainPlanner.plan_continuation(self._state, user_message)
        if self._state.pending_human_request is not None:
            self._state.status = AgentStatus.WAITING_FOR_HUMAN
        elif self._state.plan and any(s.status == TaskStepStatus.PENDING for s in self._state.plan):
            self._state.status = AgentStatus.PLANNING
        else:
            if not self._state.errors:
                self._state.errors.append("Continuation plan produced no executable steps.")
            self._state.status = AgentStatus.FAILED

    def _start_new_task(self, objective: str) -> None:
        self._state.reset_for_new_task(objective)

    def _build_result(self) -> MainTaskResult:
        steps_completed = sum(1 for s in self._state.plan if s.status == TaskStepStatus.COMPLETED)
        steps_failed = sum(1 for s in self._state.plan if s.status == TaskStepStatus.FAILED)

        outcome = None
        if self._state.status == AgentStatus.COMPLETED:
            evidence = [
                f"{s.id}: {s.result_summary}"
                for s in self._state.plan
                if s.status == TaskStepStatus.COMPLETED and s.result_summary
            ]
            outcome = OutcomeEvaluation(objective_achieved=True, evidence=evidence)
        elif self._state.status in {AgentStatus.FAILED, AgentStatus.CANCELLED}:
            unmet = [
                s.description
                for s in self._state.plan
                if s.status not in {TaskStepStatus.COMPLETED, TaskStepStatus.SKIPPED}
            ]
            outcome = OutcomeEvaluation(objective_achieved=False, unmet_conditions=unmet)

        artifacts = [
            Artifact(alias=alias, path=path)
            for alias, path in self._state.artifact_registry.items()
        ]
        trace_html_path = (
            str(Path(self._state.run_dir) / "trace.html")
            if self._state.run_dir and self._state.trace_path
            else None
        )

        rb_version = None
        rb_hash = None
        if flag_enabled("ATLAS_RULEBOOK_ENABLED", True):
            try:
                rb = get_rulebook()
                rb_version = rb.rulebook_version
                rb_hash = rb.rulebook_hash
            except RulebookError:
                pass

        return MainTaskResult(
            session_id=self._state.session_id,
            status=self._state.status,
            summary=self._build_summary(),
            answer=self._state.final_answer,
            objective=self._state.task.objective,
            outcome=outcome,
            artifacts=artifacts,
            human_intervention=self._state.pending_human_request,
            errors=list(self._state.errors),
            trace_path=self._state.trace_path,
            trace_html_path=trace_html_path,
            token_usage=self._state.token_usage.model_copy(),
            steps_completed=steps_completed,
            steps_failed=steps_failed,
            steps_total=len(self._state.plan),
            memory_receipts=list(self._state.memory_receipts),
            rulebook_version=rb_version,
            rulebook_hash=rb_hash,
        )

    def _build_progress_result(self) -> MainTaskResult:
        steps_completed = sum(1 for s in self._state.plan if s.status == TaskStepStatus.COMPLETED)
        total = len(self._state.plan)

        summary_parts = [
            f"Task: {self._state.task.objective}",
            f"Status: {self._state.status.value}",
            f"Progress: {steps_completed}/{total} steps completed",
        ]
        if self._state.pending_human_request:
            summary_parts.append(f"Waiting for human: {self._state.pending_human_request.prompt}")
        if self._state.completed_steps_log:
            summary_parts.append("Recent completions:")
            summary_parts.extend(f"  - {entry}" for entry in self._state.completed_steps_log[-3:])

        trace_html_path = (
            str(Path(self._state.run_dir) / "trace.html")
            if self._state.run_dir and self._state.trace_path
            else None
        )

        return MainTaskResult(
            session_id=self._state.session_id,
            status=self._state.status,
            summary="\n".join(summary_parts),
            objective=self._state.task.objective,
            human_intervention=self._state.pending_human_request,
            trace_path=self._state.trace_path,
            trace_html_path=trace_html_path,
            token_usage=self._state.token_usage.model_copy(),
            steps_completed=steps_completed,
            steps_total=total,
        )

    def _build_summary(self) -> str:
        objective = self._state.task.objective
        if self._state.status == AgentStatus.COMPLETED:
            return f"Task completed: {objective}"
        if self._state.status == AgentStatus.FAILED:
            tail = f" ({self._state.errors[-1]})" if self._state.errors else ""
            return f"Task failed: {objective}{tail}"
        if self._state.status == AgentStatus.CANCELLED:
            return f"Task cancelled: {objective}"
        if self._state.status == AgentStatus.WAITING_FOR_HUMAN:
            reason = self._state.human_intervention_reason or "Human input required."
            return f"Waiting for user input: {reason}"
        return f"Task {self._state.status.value.lower()}: {objective}"
