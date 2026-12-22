from datetime import datetime, timezone
from time import monotonic
import os
import re

from capabilities.cancellation import is_cancelled

from .models import (
    ActionRecord,
    AgentStatus,
    DesktopAgentState,
    ObservationScope,
    ToolCall,
    ToolResult,
    ErrorType,
)
from .observer import ObservationManager
from .context import ContextManager
from .llm import LLMEngine, LLMResponseType, get_code_max_tokens, get_max_tokens
from .recovery import LoopGuard
from .recovery import RecoveryManager
from .planner import LocalPlanner
from .tools.registry import ToolRegistry
from .verifier import VerificationManager
from .tracer import record_event


class ToolExecutor:
    registry = ToolRegistry()

    @classmethod
    def execute(cls, tool_call: ToolCall) -> ToolResult:
        record_event(
            "TOOL",
            "tool_call_started",
            tool_name=tool_call.tool_name,
            arguments=tool_call.arguments,
            call_id=tool_call.call_id,
        )
        started = monotonic()
        result = cls.registry.execute(tool_call)
        elapsed = monotonic() - started
        result.metadata["elapsed_seconds"] = elapsed
        record_event(
            "TOOL",
            "tool_call_completed",
            tool_name=tool_call.tool_name,
            call_id=tool_call.call_id,
            success=result.success,
            status=result.status,
            elapsed_seconds=elapsed,
            output=result.output,
            error=result.error,
        )
        return result


_CODE_OUTPUT_PATTERN = re.compile(
    r"(?:\bcreate_pdf_from_html\b|\bcreate_excel_workbook\b|\bwrite_file\b|"
    r"\.(?:html?|pdf|xlsx|xlsm|csv|py|js|ts|tsx|jsx|css|json|sql|xml|ya?ml|md)\b|"
    r"\b(?:html|pdf|excel|workbook|spreadsheet|code|script|program|source file|web\s*page|report)\b)",
    re.IGNORECASE,
)


class ExecutionController:
    @staticmethod
    def _needs_code_max_tokens(state: DesktopAgentState, milestone) -> bool:
        text = " ".join(
            part
            for part in (
                getattr(milestone, "description", "") or "",
                getattr(milestone, "completion_condition", "") or "",
                getattr(milestone, "expected_outcome", "") or "",
                state.task.objective or "",
                state.verification_feedback or "",
            )
            if part
        )
        return bool(_CODE_OUTPUT_PATTERN.search(text))

    @staticmethod
    def run(state: DesktopAgentState):
        obs_manager = ObservationManager()
        active_milestone_id = None
        escalated_max_tokens = False
        truncation_escalations = 0

        while state.status == AgentStatus.EXECUTING:
            if is_cancelled():
                state.status = AgentStatus.CANCELLED
                state.terminal_reason = "Task cancelled by user."
                record_event("STATE", "status_changed", status=state.status, reason="cancelled")
                break

            elapsed = (datetime.now(timezone.utc) - state.start_time).total_seconds()
            if elapsed >= state.task.budget.max_time_seconds:
                ExecutionController._fail(state, "time_budget_exhausted")
                break

            if state.llm_calls >= state.task.budget.max_llm_calls:
                ExecutionController._fail(state, "llm_budget_exhausted")
                break

            scope = obs_manager.determine_required_scope(state)
            obs_manager.refresh_if_stale(state, scope)

            current_milestone = LocalPlanner.get_current_milestone(state)
            if not current_milestone:
                VerificationManager.check_completion(state)
                continue

            if current_milestone.milestone_id != active_milestone_id:
                active_milestone_id = current_milestone.milestone_id
                escalated_max_tokens = False
                truncation_escalations = 0

            stagnation = LoopGuard.detect_no_progress(state)
            if stagnation:
                state.status = AgentStatus.RECOVERING
                record_event(
                    "STATE",
                    "status_changed",
                    status=state.status,
                    reason=stagnation,
                )
                RecoveryManager.attempt_recovery(state, stagnation)
                continue

            context_prompt = ContextManager.build(state, ToolExecutor.registry)
            remaining_seconds = max(
                1.0,
                state.task.budget.max_time_seconds - elapsed,
            )
            image_path = (
                state.current_observation.screenshot_path
                if state.vision_active and state.current_observation and os.environ.get("DESKTOP_AGENT_VISION_MODEL")
                else None
            )
            normal_max_tokens = get_max_tokens()
            code_max_tokens = get_code_max_tokens()
            request_max_tokens = (
                code_max_tokens
                if (
                    escalated_max_tokens
                    or ExecutionController._needs_code_max_tokens(state, current_milestone)
                )
                else normal_max_tokens
            )
            response = (
                LLMEngine.decide(
                    context_prompt,
                    image_path,
                    timeout=remaining_seconds,
                    max_tokens=request_max_tokens,
                )
                if image_path
                else LLMEngine.decide(
                    context_prompt,
                    timeout=remaining_seconds,
                    max_tokens=request_max_tokens,
                )
            )
            state.llm_calls += 1

            if response.type == LLMResponseType.TOOL_CALL:
                ExecutionController._execute_calls(
                    state,
                    obs_manager,
                    current_milestone,
                    [response.tool_call],
                    response.intent,
                )

            elif response.type == LLMResponseType.TOOL_SEQUENCE:
                ExecutionController._execute_calls(
                    state,
                    obs_manager,
                    current_milestone,
                    response.tool_calls,
                    response.intent,
                )

            elif response.type == LLMResponseType.MILESTONE_SATISFIED:
                record_event(
                    "MILESTONE",
                    "milestone_satisfied",
                    milestone=current_milestone,
                    evidence=response.evidence,
                    source="llm_decision",
                )
                LocalPlanner.advance_milestone(state, response.evidence)

            elif response.type == LLMResponseType.TASK_COMPLETE:
                record_event(
                    "TASK",
                    "task_completion_requested",
                    answer=response.answer,
                    evidence=response.evidence,
                )
                VerificationManager.check_completion(state, response.answer, response.evidence)

            elif response.type == LLMResponseType.NEEDS_HUMAN:
                state.status = AgentStatus.WAITING_FOR_HUMAN
                record_event(
                    "STATE",
                    "status_changed",
                    status=state.status,
                    reason=response.reason,
                )
                break

            elif response.type == LLMResponseType.MILESTONE_NOT_SATISFIED:
                record_event(
                    "MILESTONE",
                    "milestone_not_satisfied",
                    milestone=current_milestone,
                    evidence=response.evidence,
                )
                state.consecutive_failures += 1

            else:
                if response.truncated:
                    if request_max_tokens < code_max_tokens and truncation_escalations < 1:
                        escalated_max_tokens = True
                        truncation_escalations += 1
                        state.verification_feedback = (
                            f"Your previous JSON response was truncated at max_tokens={request_max_tokens}. "
                            f"Retrying with a higher output limit ({code_max_tokens}). Keep the response focused "
                            "or write large HTML/code in chunks using write_file(append=true)."
                        )
                        continue
                    state.verification_feedback = (
                        f"Your previous JSON response was truncated at max_tokens={request_max_tokens} "
                        "before valid JSON completed. Do NOT embed the entire HTML/code/content in one tool call. "
                        "Write it in smaller chunks using write_file(path=..., content=..., append=false) for part 1 "
                        "and write_file(..., append=true) for remaining chunks, then pass source_html_path to "
                        "create_pdf_from_html (or keep HTML/CSS compact)."
                    )
                else:
                    state.verification_feedback = (
                        f"Decision response could not be parsed: {response.reason or 'Invalid response format'}"
                    )
                state.consecutive_failures += 1
                if state.consecutive_failures > 3:
                    ExecutionController._fail(state, "repeated_llm_parse_errors")
                    break

    @staticmethod
    def _execute_calls(state, obs_manager, milestone, tool_calls, intent):
        is_batch = len(tool_calls) > 1
        batch_policy = None
        if is_batch:
            batch_policies = [ToolExecutor.registry.batch_policy(call) for call in tool_calls]
            batch_policy = batch_policies[0] if len(set(batch_policies)) == 1 else None
            rejection_reason = None
            if batch_policy not in {ToolRegistry.READ_ONLY, ToolRegistry.INPUT_SEQUENCE}:
                rejection_reason = (
                    "Batch only independent read-only calls or predictable input actions "
                    "in one foreground window. State-changing and ambiguous calls must run alone."
                )
            elif any(
                call.tool_name == "get_screenshot" and index != len(tool_calls) - 1
                for index, call in enumerate(tool_calls)
            ):
                rejection_reason = "get_screenshot must be the final action in a batch."

            if rejection_reason:
                state.verification_feedback = rejection_reason
                record_event(
                    "TOOL",
                    "tool_sequence_rejected",
                    reason=rejection_reason,
                    tool_names=[call.tool_name for call in tool_calls],
                    policies=batch_policies,
                )
                return

            record_event(
                "TOOL",
                "tool_sequence_started",
                policy=batch_policy,
                tool_names=[call.tool_name for call in tool_calls],
                call_ids=[call.call_id for call in tool_calls],
            )

        def stop_sequence(reason):
            if is_batch:
                record_event(
                    "TOOL",
                    "tool_sequence_stopped",
                    reason=reason,
                    policy=batch_policy,
                )

        initial_window = (
            state.current_observation.active_window.hwnd
            if state.current_observation and state.current_observation.active_window
            else None
        )
        for index, tool_call in enumerate(tool_calls):
            if is_cancelled():
                stop_sequence("cancelled")
                state.status = AgentStatus.CANCELLED
                state.terminal_reason = "Task cancelled by user."
                record_event("STATE", "status_changed", status=state.status, reason="cancelled")
                return
            objective = state.task.objective.lower()
            creating_document = re.search(r"\b(create|start|make)\b.*\b(new|document|note|file)\b", objective)
            keys = [str(key).lower() for key in tool_call.arguments.get("keys", [])]
            pasting = tool_call.tool_name == "keyboard_shortcut" and "ctrl" in keys and "v" in keys
            if creating_document and (tool_call.tool_name in {"keyboard_type", "type_in_element"} or pasting):
                tree = state.current_observation.ui_tree.tree if state.current_observation and state.current_observation.ui_tree else []
                editing_existing = any(
                    element.is_focused
                    and element.ref.control_type == "DocumentControl"
                    and bool((element.value or "").strip())
                    for element in tree
                )
                element_ref = tool_call.arguments.get("element_ref")
                control_type = (
                    element_ref.get("control_type") if isinstance(element_ref, dict)
                    else getattr(element_ref, "control_type", None)
                )
                target_document = (
                    tool_call.tool_name in {"keyboard_type", "keyboard_shortcut"}
                    or control_type == "DocumentControl"
                )
                if editing_existing and target_document:
                    state.verification_feedback = "The focused document contains existing content. Create a new document before typing."
                    state.consecutive_failures += 1
                    if state.consecutive_failures >= state.task.budget.max_consecutive_failures:
                        ExecutionController._fail(state, state.verification_feedback)
                    stop_sequence("existing_document_protected")
                    return
            if state.action_history:
                previous = state.action_history[-1]
                if (
                    not previous.tool_result.success
                    and previous.tool_result.error
                    and previous.tool_result.error.type == ErrorType.VALIDATION_ERROR
                    and previous.tool_call.tool_name == tool_call.tool_name
                    and previous.tool_call.arguments == tool_call.arguments
                ):
                    state.verification_feedback = (
                        f"Repeated invalid tool call {tool_call.tool_name}. "
                        f"{previous.tool_result.error.message}"
                    )
                    state.consecutive_failures += 1
                    if state.consecutive_failures >= state.task.budget.max_consecutive_failures:
                        ExecutionController._fail(state, state.verification_feedback)
                    stop_sequence("repeated_invalid_tool_call")
                    return
            if (
                tool_call.tool_name == "get_screenshot"
                and not os.environ.get("DESKTOP_AGENT_VISION_MODEL")
                and state.action_history
                and state.action_history[-1].tool_call.tool_name == "get_screenshot"
            ):
                state.verification_feedback = "Repeated screenshots provide no visual evidence without DESKTOP_AGENT_VISION_MODEL. Use UI tools or report the limitation."
                stop_sequence("repeated_screenshot_without_vision")
                return
            elapsed = (datetime.now(timezone.utc) - state.start_time).total_seconds()
            if elapsed >= state.task.budget.max_time_seconds:
                stop_sequence("time_budget_exhausted")
                ExecutionController._fail(state, "time_budget_exhausted")
                return
            if state.total_actions >= state.task.budget.max_actions:
                stop_sequence("action_budget_exhausted")
                ExecutionController._fail(state, "action_budget_exhausted")
                return

            result = ToolExecutor.execute(tool_call)
            LoopGuard.record_tool_progress(state, tool_call, result)
            if tool_call.tool_name == "get_screenshot" and tool_call.arguments.get("analyze") is True and result.success:
                state.vision_active = bool(os.environ.get("DESKTOP_AGENT_VISION_MODEL"))
            state.action_history.append(
                ActionRecord(
                    milestone_id=milestone.milestone_id,
                    observation=state.current_observation,
                    llm_intent=intent or "No intent provided",
                    tool_call=tool_call,
                    tool_result=result,
                )
            )
            state.total_actions += 1
            obs_manager.mark_stale()

            loop_warning = LoopGuard.detect_loop(state.action_history)
            if loop_warning:
                state.status = AgentStatus.RECOVERING
                record_event(
                    "STATE",
                    "status_changed",
                    status=state.status,
                    reason=loop_warning,
                )
                RecoveryManager.attempt_recovery(state, loop_warning)
                stop_sequence(loop_warning)
                return

            if not result.success:
                state.consecutive_failures += 1
                if batch_policy == ToolRegistry.READ_ONLY and index < len(tool_calls) - 1:
                    continue
                if state.consecutive_failures > state.task.budget.max_consecutive_failures:
                    state.status = AgentStatus.RECOVERING
                    record_event(
                        "STATE",
                        "status_changed",
                        status=state.status,
                        reason="repeated_tool_failures",
                    )
                    RecoveryManager.attempt_recovery(state, "Repeated tool failures")
                    stop_sequence("repeated_tool_failures")
                    return
                stop_sequence("tool_failed")
                return
            else:
                state.consecutive_failures = 0
                state.verification_feedback = None

            if state.read_only_repeat_count >= 3:
                state.read_only_repeat_count = 0
                record_event(
                    "VERIFY",
                    "repeated_read_observation",
                    tool_name=tool_call.tool_name,
                )
                VerificationManager.check_completion(state)
                if state.status != AgentStatus.EXECUTING:
                    stop_sequence(f"status_changed:{state.status.value}")
                    return

            if is_batch and index < len(tool_calls) - 1:
                obs_manager.refresh_if_stale(state, obs_manager.determine_required_scope(state))
                current_window = (
                    state.current_observation.active_window.hwnd
                    if state.current_observation and state.current_observation.active_window
                    else None
                )
                if (
                    batch_policy == ToolRegistry.INPUT_SEQUENCE
                    and initial_window is not None
                    and current_window != initial_window
                ):
                    stop_sequence("active_window_changed")
                    return

        if is_batch:
            record_event(
                "TOOL",
                "tool_sequence_completed",
                policy=batch_policy,
                count=len(tool_calls),
            )

    @staticmethod
    def _fail(state, reason):
        state.status = AgentStatus.FAILED
        state.terminal_reason = reason
        state.verification_feedback = reason
        record_event("STATE", "status_changed", status=state.status, reason=reason)
